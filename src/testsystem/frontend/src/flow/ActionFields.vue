<script setup lang="ts">
/**
 * 动作字段表单：按动作类型渲染对应参数项（通讯、延时、固件烧录、Carvera 设备等）。
 * 通讯类动作（发送并等待响应 / 仅发送 / 等待接收）可单独设置数据转换：下发格式、响应解析、CAN ID，
 * 不设置时沿用测试项所选通讯项的配置。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import NumericInput from "../components/NumericInput.vue";
import { carveraOperations, carveraParamSpecs, codecProtocols, receiveModeLabels, sad350Operations, sendModeLabels } from "../lib/constants";
import type { CarveraParamSpec } from "../lib/constants";
import { backendLabels } from "../lib/flashBackends";
import { resolveInputMode } from "../lib/inputMode";
import type { FrameSpec, ParseSpec } from "../lib/types";
import { loadCarveraFileOptions } from "../stores/carveraFiles";
import { openLocalFilePicker } from "../stores/modals";
import { data } from "../stores/data";
import { hubMode } from "../stores/hubMode";
import DecimalListInput from "./DecimalListInput.vue";
import AssertionFields from "./AssertionFields.vue";
import ForeachActionsEditor from "./ForeachActionsEditor.vue";
import { commItems, loadCommItems } from "../stores/commItems";
import CodecFields from "./CodecFields.vue";
import FrameFieldsEditor from "./FrameFieldsEditor.vue";
import JsonField from "./JsonField.vue";
import ParseFieldsEditor from "./ParseFieldsEditor.vue";
import SignalSelector from "./SignalSelector.vue";
import VariablePicker from "./VariablePicker.vue";
import { createAction, defaultExecuteParams } from "./model";
import type { Action, Assertion } from "./types";
import { actionLabels } from "./types";

/** 动作参数编辑表单：按动作类型渲染对应字段；Modbus/J-Link/Carvera 的 execute 提供结构化参数。
 *  simple=true（简易模式）隐藏下发/响应解析格式等高级字段；若动作本身已配置高级转换则照常显示，避免设置被隐藏。 */
const props = defineProps<{ action: Action; protocol?: string; comm?: string; simple?: boolean; sub?: boolean }>();
const emit = defineEmits<{ change: [action: Action] }>();

onMounted(() => {
  if (!commItems.loaded && !commItems.items.length) loadCommItems().catch(() => undefined);
});

/** 动作自带 comm 覆盖时，按该通讯项的协议类型渲染参数表单（如 carvera 测试项里调 sad350 光栅操作）。 */
const effectiveProtocol = computed(() => {
  const overrideComm = String(props.action.comm || "").trim();
  if (overrideComm) {
    const found = commItems.items.find((item) => item.name === overrideComm);
    if (found?.protocol) return found.protocol;
  }
  return props.protocol || "";
});
/** 模板内 bare `protocol` 统一取有效协议（动作级 comm 覆盖优先）。 */
const protocol = effectiveProtocol;

const availableActionLabels = computed<Record<string, string>>(() => {
  if (!props.sub) return actionLabels;
  const out: Record<string, string> = {};
  for (const [key, label] of Object.entries(actionLabels)) if (key !== "foreach") out[key] = label;
  return out;
});

const foreachActions = computed<Action[]>(() => Array.isArray(props.action.actions) ? (props.action.actions as Action[]) : []);

function setActionComm(event: Event) {
  const value = (event.target as HTMLSelectElement).value;
  update({ comm: value || undefined });
}

function setVarValue(event: Event) {
  update({ value: inputValue(event) });
}

function commitVarValue(event: Event) {
  const raw = inputValue(event);
  const text = raw.trim();
  if ((text.startsWith("[") && text.endsWith("]")) || (text.startsWith("{") && text.endsWith("}"))) {
    try {
      update({ value: JSON.parse(text) });
      return;
    } catch {
      update({ value: raw });
      return;
    }
  }
  update({ value: decimalOrText(raw) });
}

function toggleJogAxis(axis: string, checked: boolean) {
  const cur = Array.isArray(props.action.axes) ? props.action.axes.map(String) : ["X", "Y", "Z"];
  const next = checked ? (cur.includes(axis) ? cur : [...cur, axis]) : cur.filter((a) => a !== axis);
  update({ axes: next.length ? next : undefined });
}

function foreachItemsText(items: unknown): string {
  return Array.isArray(items) ? items.join(", ") : String(items ?? "");
}

const foreachDraft = ref(foreachItemsText(props.action.items));
const foreachFocused = ref(false);

watch(() => props.action.items, (next) => {
  if (!foreachFocused.value) foreachDraft.value = foreachItemsText(next);
});

function parseForeachItems(raw: string): unknown {
  const text = raw.trim();
  if (text.includes("${")) return raw;
  if (!text) return [];
  const parts = text.split(/[,，]/).map((p) => p.trim()).filter(Boolean);
  if (parts.length && parts.every((p) => /^[+-]?(?:\d+\.?\d*|\.\d+)$/.test(p))) {
    return parts.map(Number);
  }
  return parts;
}

function onForeachItemsFocus() {
  foreachFocused.value = true;
  foreachDraft.value = foreachItemsText(props.action.items);
}

function setForeachItems(event: Event) {
  foreachDraft.value = inputValue(event);
  update({ items: parseForeachItems(foreachDraft.value) });
}

function commitForeachItems() {
  update({ items: parseForeachItems(foreachDraft.value) });
  foreachFocused.value = false;
  foreachDraft.value = foreachItemsText(props.action.items);
}

/** 变量下拉插入的文本：直接拼在字段现有内容后面（字段一般是空或 `${x}` 之类的小片段）。 */
function tokenValue(current: unknown, token: string): string {
  return `${current ?? ""}${token}`;
}

/** “读取设备信号”动作已选的键名（脏数据时退回空数组）。 */
const selectedSignals = computed<string[]>(() => {
  const value = props.action.signals;
  return Array.isArray(value) ? value.filter((key): key is string => typeof key === "string") : [];
});

const firmware = computed(() => data.firmware);
/** 烧录通道候选：固件烧录页维护；未加载/未配置时空列表，下拉里只剩"默认通道"。 */
const flashProfiles = computed(() => data.flashProfiles?.profiles ?? []);
const params = computed<Record<string, unknown>>(() => (props.action.params || {}) as Record<string, unknown>);
const operation = computed(() => String(props.action.operation || ""));
const assertion = computed(() => props.action as unknown as Assertion);

// ---------- 通讯动作的数据转换（下发格式 / 响应解析 / CAN ID） ----------

/** 当前协议是否使用通用编解码：是，动作里才能单独设置数据转换。 */
const codecCapable = computed(() => codecProtocols.has(effectiveProtocol.value));
const sendMode = computed(() => String(props.action.send_mode || "config"));
const receiveMode = computed(() => String(props.action.receive_mode || "config"));
/** 动作里保存的覆盖项：键名与通讯配置页的字段一致（send_type、receive_scale…），两个方向共用一个对象。 */
const codec = computed<Record<string, any>>(() => (props.action.codec as Record<string, any>) || {});
const frame = computed<FrameSpec>(() => (props.action.frame as FrameSpec) || { fields: [] });
const parseSpec = computed<ParseSpec>(() => (props.action.parse as ParseSpec) || { fields: [] });
/** 旧版流程动作里的 encoding 字段：优先级高于通讯配置，编辑器里不再提供输入，只在存在时提示可清除。 */
const legacyEncoding = computed(() =>
  sendMode.value === "config" && ["text", "hex", "json"].includes(String(props.action.encoding)) ? String(props.action.encoding) : "");
/** 烧录高级选项是否偏离默认值：简易模式也要显示出来，避免已改过的设置被隐藏。 */
const flashOptionsCustomized = computed(() => {
  const options = (props.action.options || {}) as Record<string, unknown>;
  return (options.timeout_ms != null && options.timeout_ms !== "")
    || options.erase === false
    || options.verify === false
    || options.reset === false;
});
/** 动作是否已经带有非默认的编解码 / 帧 / 解析设置：简易模式也要把它露出来，避免高级配置被悄悄隐藏。 */
const transferCustomized = computed(() => {
  const action = props.action as Record<string, any>;
  return Boolean(
    (action.send_mode && action.send_mode !== "config")
    || (action.receive_mode && action.receive_mode !== "config")
    || (action.codec && Object.keys(action.codec).length)
    || (action.frame && ((action.frame.fields?.length ?? 0) > 0 || action.frame.header))
    || (action.parse && ((action.parse.fields?.length ?? 0) > 0 || action.parse.header))
    || (action.encoding && action.encoding !== "text")
    || action.can_id || action.response_id
  );
});
const showTransfer = computed(() => !props.simple || transferCustomized.value);

/** 选“十进制”时写入的完整默认值：编辑器里显示什么，运行时就按什么算。 */
const SEND_DECIMAL_DEFAULTS = { send_type: "uint16", send_byte_order: "big", send_scale: 1 };
const RECEIVE_DECIMAL_DEFAULTS = { receive_type: "uint16", receive_byte_order: "big", receive_offset: 0, receive_length: 0, receive_scale: 1 };

/** 新建结构化帧 / 拆分规则时的起步模板：帧头 + 一个字段 + 校验。 */
function defaultFrame(): FrameSpec {
  return {
    fields: [
      { type: "hex", value: "AA 55" },
      { type: "uint8", value: 1, byte_order: "big", scale: 1 },
      { type: "checksum", algorithm: "sum8", byte_order: "big", from: 0 },
    ],
  };
}

function defaultParse(): ParseSpec {
  return { header: "AA 55", fields: [{ name: "value", type: "uint8", byte_order: "big", scale: 1 }] };
}

function setCodec(next: Record<string, any>) {
  const action: Record<string, unknown> = { ...props.action };
  if (Object.keys(next).length) action.codec = next;
  else delete action.codec;
  emit("change", action as Action);
}

/** 切换下发格式：换掉本方向的设置（响应方向的保留），并移除与新格式无关的字段。 */
function setSendMode(mode: string) {
  const kept = Object.fromEntries(Object.entries(codec.value).filter(([key]) => !key.startsWith("send_")));
  const action: Record<string, unknown> = { ...props.action };
  delete action.send_mode;
  delete action.frame;
  delete action.encoding;  // 显式格式不再需要旧版 encoding
  if (mode !== "config") action.send_mode = mode;
  if (mode === "frame") action.frame = defaultFrame();
  const next = mode === "decimal" ? { ...kept, ...SEND_DECIMAL_DEFAULTS } : kept;
  if (Object.keys(next).length) action.codec = next;
  else delete action.codec;
  emit("change", action as Action);
}

/** 切换响应解析：换掉本方向的设置（下发方向的保留），并移除与新格式无关的字段。 */
function setReceiveMode(mode: string) {
  const kept = Object.fromEntries(Object.entries(codec.value).filter(([key]) => !key.startsWith("receive_")));
  const action: Record<string, unknown> = { ...props.action };
  delete action.receive_mode;
  delete action.parse;
  if (mode !== "config") action.receive_mode = mode;
  if (mode === "fields") action.parse = defaultParse();
  const next = mode === "decimal" ? { ...kept, ...RECEIVE_DECIMAL_DEFAULTS } : kept;
  if (Object.keys(next).length) action.codec = next;
  else delete action.codec;
  emit("change", action as Action);
}

const dataLabel = computed(() => ({
  config: "十进制数据 / 文本指令 / 变量", decimal: "十进制数值 / ${变量}", text: "文本指令", json: "JSON 数据",
}[sendMode.value] || "发送数据"));
const dataHint = computed(() => ({
  config: "数值只填十进制，多个数值用逗号分隔；数据类型、字节序和缩放由所选通讯项的配置决定，也可以在上方给这个动作单独设置。",
  decimal: "填十进制数值（可带小数），多个数值用逗号分隔；也可以填 ${变量}。按上面的数值类型、字节序和缩放转成字节。",
  text: "原样按文本发送，可以混排 ${变量}。",
  json: "填 JSON 对象或数组，按 JSON 文本发送。",
}[sendMode.value] || ""));
const saveHint = computed(() => (receiveMode.value === "fields"
  ? "拆分结果是对象：断言里用 ${变量.字段名}（如 ${response.voltage}），原始数据的十六进制在 ${变量.raw_hex}"
  : "后续动作通过 ${变量名} 使用此响应"));

/** 数据输入框的本地草稿：输入时保留原文，避免解析成对象后回显压缩 JSON 导致光标跳动。 */
function serializeData(value: unknown): string {
  return value !== null && typeof value === "object" ? JSON.stringify(value, null, 2) : String(value ?? "");
}
const dataDraft = ref(serializeData(props.action.data));
const dataFocused = ref(false);
watch(() => props.action.data, (next) => {
  if (!dataFocused.value) dataDraft.value = serializeData(next);
});
const dataText = computed(() => dataDraft.value);

function onDataFocus() {
  dataFocused.value = true;
}

function onDataBlur() {
  dataFocused.value = false;
  dataDraft.value = serializeData(props.action.data);
}

function setData(event: Event) {
  const text = inputValue(event);
  dataDraft.value = text;
  let value: unknown = text;
  // JSON 格式下，输入已是合法 JSON 对象 / 数组时按结构保存；其余（含输入到一半、${变量}）按文本
  if (sendMode.value === "json" && /^[[{]/.test(text.trim())) {
    try { value = JSON.parse(text); } catch { /* 还不是合法 JSON：先按文本保存 */ }
  }
  update({ data: value });
}

function selectValue(event: Event): string {
  return (event.target as HTMLSelectElement).value;
}

function update(patch: Partial<Action>) {
  emit("change", { ...props.action, ...patch });
}

/** 选烧录通道：选"默认通道"时删掉 flasher 字段（留空与不填都走默认通道）。 */
function updateFlasher(event: Event) {
  const name = (event.target as HTMLSelectElement).value;
  if (name) update({ flasher: name });
  else {
    const next: Record<string, unknown> = { ...props.action };
    delete next.flasher;
    emit("change", next as Action);
  }
}

/** 烧录超时：留空就删掉键，让后端按通道配置/固件大小自动估算；填了原样保存。 */
function setFlashTimeout(value: number | "") {
  const options = { ...((props.action.options || {}) as Record<string, unknown>) };
  if (value === "") delete options.timeout_ms;
  else options.timeout_ms = value;
  update({ options });
}

const bleTimeoutDefaults: Record<string, number> = {
  scan_timeout_ms: 10000, connect_timeout_ms: 10000, negotiate_timeout_ms: 10000, status_timeout_ms: 45000,
};

function setBleTimeout(key: string, value: number | "") {
  const options = { ...((props.action.options || {}) as Record<string, unknown>) };
  if (value === "") delete options[key];
  else options[key] = value;
  update({ options });
}

/** flash.variables 的文本形态：一行一个「名称=值」（值支持 ${流程变量}，运行时整体做模板渲染）。 */
const flashVariablesText = computed(() =>
  Object.entries((props.action.variables || {}) as Record<string, unknown>)
    .map(([key, value]) => `${key}=${String(value ?? "")}`)
    .join("\n"));

/** 解析变量文本写回动作：全清空就删掉键；重名取最后一行；没写 = 的行忽略。 */
function setFlashVariables(event: Event) {
  const variables: Record<string, string> = {};
  for (const line of inputValue(event).split("\n")) {
    const item = line.trim();
    const eq = item.indexOf("=");
    if (eq <= 0) continue;
    const key = item.slice(0, eq).trim();
    if (key) variables[key] = item.slice(eq + 1).trim();
  }
  const next: Record<string, unknown> = { ...props.action };
  if (Object.keys(variables).length) next.variables = variables;
  else delete next.variables;
  emit("change", next as Action);
}

/** 流程烧录的运行时串口：留空就删掉字段（兼容旧通道里保存的串口）。 */
function updateSerialPort(event: Event) {
  const port = inputValue(event).trim();
  if (port) {
    update({ serialport: port });
    return;
  }
  const next: Record<string, unknown> = { ...props.action };
  delete next.serialport;
  emit("change", next as Action);
}

function updateParam(key: string, value: unknown) {
  update({ params: { ...defaultExecuteParams(operation.value, effectiveProtocol.value), ...params.value, [key]: value } });
}

function updateNumberParam(key: string, value: number | "") {
  updateParam(key, value === "" ? undefined : value);
}

function updateActionNumber(key: string, value: number | "") {
  update({ [key]: value === "" ? undefined : value });
}

const numericExtraKeys = reactive(new Set<string>());

function isNumericExtra(key: string): boolean {
  return typeof params.value[key] === "number" || numericExtraKeys.has(key);
}

function setExtraNumberParam(key: string, value: number | "") {
  if (value === "") numericExtraKeys.add(key);
  updateNumberParam(key, value);
}

/** 光栅尺操作参数：留空即删除该键，运行时使用通讯项配置（中文参数键与后端 sad350.py 一致）。 */
function setSad350Param(key: string, value: unknown) {
  const next: Record<string, unknown> = { ...(params.value || {}) };
  if (value === "" || value === undefined) delete next[key];
  else next[key] = value;
  update({ params: next });
}

/** Carvera execute 兜底参数键：凡 action.params 里存在但预设表单未列出的键，一律照常显示可编辑，绝不隐藏。 */
const extraCarveraParamKeys = computed<string[]>(() => {
  const specKeys = new Set((carveraParamSpecs[operation.value] || []).map((spec) => spec.key));
  if (operation.value === "list_files") specKeys.add("detailed");
  return Object.keys(params.value || {}).filter((key) => !specKeys.has(key));
});

function onTypeChange(event: Event) {
  emit("change", createAction((event.target as HTMLSelectElement).value, effectiveProtocol.value));
}

function onOperationChange(event: Event) {
  const nextOp = (event.target as HTMLSelectElement).value;
  update({ operation: nextOp, params: defaultExecuteParams(nextOp, effectiveProtocol.value) });
}

function inputValue(event: Event): string {
  return (event.target as HTMLInputElement).value;
}

// 聚焦加载设备文件路径做前端去抖 + 同参数短缓存（store/carveraFiles.ts 内部仍有目录回退与请求逻辑，不改 store）
const CARVERA_FOCUS_DEBOUNCE_MS = 200;
const CARVERA_FOCUS_CACHE_MS = 3000;
let carveraFocusTimer: ReturnType<typeof setTimeout> | null = null;
let lastCarveraFocusKey = "";
let lastCarveraFocusAt = 0;

function onCarveraPickerFocus(mode: "file" | "dir" | "any", event: Event) {
  const current = inputValue(event);
  const key = `${mode}|${current}`;
  if (carveraFocusTimer !== null) clearTimeout(carveraFocusTimer);
  if (key === lastCarveraFocusKey && Date.now() - lastCarveraFocusAt < CARVERA_FOCUS_CACHE_MS) return;
  carveraFocusTimer = setTimeout(() => {
    carveraFocusTimer = null;
    lastCarveraFocusKey = key;
    lastCarveraFocusAt = Date.now();
    void loadCarveraFileOptions(mode, current);
  }, CARVERA_FOCUS_DEBOUNCE_MS);
}

onBeforeUnmount(() => {
  if (carveraFocusTimer !== null) clearTimeout(carveraFocusTimer);
});

/** 输入文本智能转型：纯十进制数字转 Number，其余保持字符串。 */
function decimalOrText(text: string): unknown {
  const trimmed = text.trim();
  return /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/.test(trimmed) ? Number(trimmed) : text;
}

/** 「文本提数」的捕获组：纯数字按序号存，其余按名称；清空则删掉这个键（留空 = 第 1 个捕获组）。 */
function setExtractGroup(event: Event) {
  const text = inputValue(event).trim();
  update({ group: text === "" ? undefined : /^\d+$/.test(text) ? Number(text) : text });
}

/** 「文本提数」存为什么类型：auto 是后端的缺省值，选它就不往流程 JSON 里写这个键。 */
function setExtractValueType(value: string) {
  update({ value_type: value === "auto" ? undefined : value });
}

/** 「文本提数」没匹配到时存的值：清空 = 没匹配到判失败（删掉这个键）；输入像数字就按数字存。 */
function setExtractDefault(event: Event) {
  const text = inputValue(event);
  update({ default: text.trim() === "" ? undefined : text });
}

function commitExtractDefault(event: Event) {
  const text = inputValue(event);
  update({ default: text.trim() === "" ? undefined : decimalOrText(text) });
}

/** 人工确认/输入的可选超时 ms：清空 = 一直等（删掉这个键）。 */
function setInteractionTimeout(value: number | "") {
  update({ timeout_ms: value === "" ? undefined : value });
}

/** 人工输入的可选范围边界：清空 = 不限制（删掉这个键）。 */
function setInputBound(key: "min" | "max", value: number | "") {
  update({ [key]: value === "" ? undefined : value });
}

/** 人工输入的弹窗形式：选“自动判断”就不往流程 JSON 里写这个键（运行时按范围 / 单位 / 提示文字判断）。 */
function setInputMode(event: Event) {
  const value = selectValue(event);
  update({ input_mode: value === "auto" ? undefined : value });
}

/** 弹窗形式下方的说明：自动判断时把判断结果和规则写出来，编辑的人不用跑一遍也知道会弹成什么样。 */
const inputModeHint = computed(() => {
  const mode = props.action.input_mode;
  const choice = "「是」记 1、「否」记 0，后面的断言照常判断这个变量。";
  if (mode === "yes_no") return `弹窗显示「是 / 否」两个按钮：${choice}最小值 / 最大值需包含 0 和 1。`;
  if (mode === "number") return "弹窗显示数值输入框，员工填数提交（即使范围是 0~1）。";
  if (mode === "text") return "弹窗显示文本输入框：可填字母与数字（如探针激光刻字编号），以文本形式保存并写入报告。";
  return resolveInputMode(props.action) === "yes_no"
    ? `按当前设置，运行时显示「是 / 否」按钮（范围 0~1、未填单位、提示以问号结尾）：${choice}`
    : "按当前设置，运行时显示数值输入框。允许范围是 0~1、没填单位且提示文字以问号结尾时，会自动改成「是 / 否」按钮（是=1、否=0）。";
});

/** 人工输入的下发命令：清空 = 只存变量不下发（删掉这个键）。 */
function setInputSendData(event: Event) {
  const text = inputValue(event);
  update({ send_data: text.trim() === "" ? undefined : text });
}

// execute 动作的设备操作选项（Modbus / J-Link / Carvera），与 protocols.py 的执行分支一一对应
const modbusOperations: Record<string, string> = {
  read_holding_registers: "读保持寄存器",
  read_input_registers: "读输入寄存器",
  read_coils: "读线圈",
  read_discrete_inputs: "读离散输入",
  write_register: "写单个寄存器",
  write_coil: "写单个线圈",
};
const jlinkOperations: Record<string, string> = {
  read_memory: "读内存",
  write_memory: "写内存",
  read_register: "读寄存器",
  write_register: "写寄存器",
  reset: "复位",
  halt: "暂停",
  go: "运行",
};
const operationOptions = computed<Record<string, string>>(() =>
  effectiveProtocol.value === "modbus" ? { ...modbusOperations, ...sad350Operations }
    : effectiveProtocol.value === "jlink" ? jlinkOperations : carveraOperations);
/** 当前选中的是不是光栅尺 SAD350 中文操作（挂在 Modbus 协议下，参数与 Modbus 寄存器操作不同）。 */
const sad350Operation = computed(() => {
  const op = operation.value;
  return Object.prototype.hasOwnProperty.call(sad350Operations, op) ? op : "";
});
/** 光栅尺单值读取操作：可选“数值格式”（跟随通讯配置 / 小数显示 / 原始整数）。 */
const sad350SingleRead = computed(() =>
  ["读取X轴坐标", "读取Y轴坐标", "读取Z轴坐标", "读取U轴坐标", "读取W轴坐标"].includes(operation.value));

/** 「浏览…」：打开工作站文件弹窗选择本地路径回填；选本地文件而设备路径为空时自动带出 /sd/gcodes/<文件名>。 */
function openPicker(spec: CarveraParamSpec) {
  const devicePath = String(params.value.path ?? "");
  const fileName = (devicePath || String(params.value[spec.key] ?? "")).split(/[\\/]/).filter(Boolean).pop() || "download.nc";
  openLocalFilePicker({
    mode: spec.localPicker || "open",
    current: String(params.value[spec.key] ?? ""),
    fileName,
    onPick: (path) => {
      const patch: Record<string, unknown> = { ...params.value, [spec.key]: path };
      if (spec.key === "local_path" && !String(params.value.path ?? "").trim()) {
        patch.path = `/sd/gcodes/${path.split(/[\\/]/).filter(Boolean).pop()}`;
      }
      update({ params: patch });
    },
  });
}
</script>

<template>
  <label class="pilot-field">
    <span>动作类型</span>
    <select :value="action.type" @change="onTypeChange">
      <option v-for="(label, key) in availableActionLabels" :key="key" :value="key">{{ label }}</option>
    </select>
  </label>

  <label v-if="['execute', 'request', 'send', 'receive', 'read_signals'].includes(action.type)" class="pilot-field">
    <span>通讯项覆盖（可选，用于同一测试项内调用其他协议设备）</span>
    <select :value="String(action.comm ?? '')" @change="setActionComm">
      <option value="">跟随测试项默认通讯项</option>
      <option v-for="item in commItems.items" :key="item.name" :value="item.name">{{ item.label || item.name }}（{{ item.name }} · {{ item.protocol_label || item.protocol }}）</option>
    </select>
    <small class="pilot-field-hint">例如测试项默认 Carvera 走位，本动作选「光栅尺通讯 sad350」即可在同一测试项里直接读光栅尺。</small>
  </label>

  <template v-if="['request', 'send'].includes(action.type)">
    <template v-if="codecCapable && showTransfer">
      <label class="pilot-field">
        <span>下发格式</span>
        <select :value="sendMode" @change="setSendMode(selectValue($event))">
          <option v-for="(label, key) in sendModeLabels" :key="key" :value="key">{{ label }}</option>
        </select>
        <small v-if="sendMode === 'config'" class="pilot-field-hint">按所选通讯项的“下发编码”设置转换（在通讯配置页修改）。</small>
      </label>
      <p v-if="legacyEncoding" class="transfer-note transfer-legacy">
        此动作带有旧版编码设置「{{ legacyEncoding }}」，它优先于通讯配置。
        <button type="button" class="text-button" @click="update({ encoding: undefined })">清除，改为沿用通讯配置</button>
      </p>
    </template>
    <label v-if="sendMode !== 'frame'" class="pilot-field">
      <span>{{ dataLabel }}</span>
      <span class="pilot-token-wrap">
        <textarea rows="2" inputmode="decimal" :value="dataText" @focus="onDataFocus" @blur="onDataBlur" @input="setData" />
        <VariablePicker v-if="sendMode !== 'json'" :protocol="protocol" :comm="comm" @pick="(token: string) => update({ data: tokenValue(dataText, token) })" />
      </span>
      <small class="pilot-field-hint">{{ dataHint }}</small>
    </label>
    <CodecFields v-if="codecCapable && sendMode === 'decimal'" :model-value="codec" direction="send" @update:model-value="setCodec" />
    <FrameFieldsEditor v-else-if="sendMode === 'frame'" :model-value="frame" @update:model-value="(value) => update({ frame: value })" />
    <div v-if="protocol === 'can' && (!simple || action.can_id || action.response_id)" class="pilot-field-grid">
      <label class="pilot-field">
        <span>发送 ID（CAN）</span>
        <input :value="String(action.can_id ?? '')" placeholder="留空用通讯配置" @input="update({ can_id: inputValue($event) })">
      </label>
      <label v-if="action.type === 'request'" class="pilot-field">
        <span>响应 ID（CAN）</span>
        <input :value="String(action.response_id ?? '')" placeholder="留空用通讯配置" @input="update({ response_id: inputValue($event) })">
      </label>
    </div>
  </template>

  <template v-if="action.type === 'receive'">
    <label class="pilot-field"><span>响应保存为</span><input :value="String(action.save_as ?? '')" @input="update({ save_as: inputValue($event) })"></label>
    <div class="pilot-field-grid">
      <label class="pilot-field"><span>超时 ms</span><NumericInput integer placeholder="1000" :value="(action.timeout_ms as number | undefined)" @input="updateActionNumber('timeout_ms', $event)" /></label>
      <label class="pilot-field"><span>字节数</span><NumericInput integer placeholder="4096" :value="(action.size as number | undefined)" @input="updateActionNumber('size', $event)" /></label>
    </div>
  </template>

  <template v-if="action.type === 'request' || action.type === 'receive'">
    <template v-if="codecCapable && showTransfer">
      <label class="pilot-field">
        <span>响应解析</span>
        <select :value="receiveMode" @change="setReceiveMode(selectValue($event))">
          <option v-for="(label, key) in receiveModeLabels" :key="key" :value="key">{{ label }}</option>
        </select>
        <small v-if="receiveMode === 'config'" class="pilot-field-hint">按所选通讯项的“响应解析”设置转换（在通讯配置页修改）。</small>
      </label>
      <CodecFields v-if="receiveMode === 'decimal'" :model-value="codec" direction="receive" @update:model-value="setCodec" />
      <ParseFieldsEditor v-else-if="receiveMode === 'fields'" :model-value="parseSpec" @update:model-value="(value) => update({ parse: value })" />
    </template>
    <label v-if="action.type === 'request'" class="pilot-field">
      <span>响应保存为</span>
      <input :value="String(action.save_as ?? '')" @input="update({ save_as: inputValue($event) })">
      <small class="pilot-field-hint">{{ saveHint }}</small>
    </label>
  </template>

  <template v-if="action.type === 'execute'">
    <label class="pilot-field">
      <span>设备操作</span>
      <select v-if="['modbus', 'jlink', 'carvera'].includes(protocol || '')" :value="operation" @change="onOperationChange">
        <option v-for="(label, key) in operationOptions" :key="key" :value="key">{{ label }}</option>
      </select>
      <input v-else :value="operation" @input="update({ operation: inputValue($event) })">
    </label>

    <template v-if="protocol === 'modbus'">
      <label v-if="['read_holding_registers', 'read_input_registers', 'read_coils', 'read_discrete_inputs', 'write_register', 'write_coil'].includes(operation)" class="pilot-field">
        <span>寄存器地址（十进制）</span><NumericInput integer :value="(params.address as number | undefined)" @input="updateParam('address', $event === '' ? undefined : $event)" />
      </label>
      <label v-if="['read_holding_registers', 'read_input_registers', 'read_coils', 'read_discrete_inputs'].includes(operation)" class="pilot-field">
        <span>读取数量</span><NumericInput integer :value="(params.count as number | undefined)" @input="updateParam('count', $event === '' ? undefined : $event)" />
      </label>
      <label v-if="operation === 'write_register'" class="pilot-field">
        <span>写入值（十进制）</span><NumericInput :value="(params.value as number | string | undefined)" @input="updateParam('value', $event === '' ? undefined : $event)" />
      </label>
      <label v-if="operation === 'write_coil'" class="pilot-field">
        <span>线圈值</span>
        <select :value="String(params.value === true ? 1 : params.value === false ? 0 : params.value ?? 0)" @change="updateParam('value', Number(inputValue($event)))">
          <option value="0">0 · 断开</option><option value="1">1 · 闭合</option>
        </select>
      </label>
      <template v-if="sad350Operation">
        <p class="pilot-field-hint">
          光栅尺 SAD350 操作使用所选通讯项（如“光栅尺通讯”）的串口、波特率、设备 ID 与稳定性配置；结果均为十进制数。坐标默认按状态字小数位换算成小数（如 12.34），原始整数在“X轴原始值”里。
        </p>
        <label class="pilot-field">
          <span>稳定次数</span>
          <NumericInput integer :value="(params['稳定次数'] as number | undefined)" placeholder="留空用通讯配置（默认 3）" @input="setSad350Param('稳定次数', $event === '' ? undefined : $event)" />
        </label>
        <label class="pilot-field">
          <span>超时毫秒</span>
          <NumericInput integer :value="(params['超时毫秒'] as number | undefined)" placeholder="留空用通讯配置（默认 1500）" @input="setSad350Param('超时毫秒', $event === '' ? undefined : $event)" />
        </label>
        <label class="pilot-field">
          <span>重试次数</span>
          <NumericInput integer :value="(params['重试次数'] as number | undefined)" placeholder="留空用通讯配置（默认 2）" @input="setSad350Param('重试次数', $event === '' ? undefined : $event)" />
        </label>
        <label v-if="sad350SingleRead" class="pilot-field">
          <span>数值格式</span>
          <select
            :value="['decimal', 'raw'].includes(String(params['数值格式'])) ? String(params['数值格式']) : ''"
            @change="setSad350Param('数值格式', selectValue($event))"
          >
            <option value="">跟随通讯配置</option>
            <option value="decimal">小数显示（按状态字小数位，float）</option>
            <option value="raw">原始整数</option>
          </select>
        </label>
        <label v-if="sad350Operation.startsWith('清零')" class="pilot-field">
          <span>清零回读校验</span>
          <select
            :value="params['回读校验'] === true ? '1' : params['回读校验'] === false ? '0' : ''"
            @change="setSad350Param('回读校验', selectValue($event) === '' ? '' : selectValue($event) === '1')"
          >
            <option value="">跟随通讯配置</option>
            <option value="1">是（回读坐标为 0 才算成功）</option>
            <option value="0">否（只发送清零命令）</option>
          </select>
        </label>
      </template>
    </template>

    <template v-if="protocol === 'jlink'">
      <label v-if="['read_memory', 'write_memory'].includes(operation)" class="pilot-field">
        <span>内存地址（十进制）</span><NumericInput integer :value="(params.address as number | undefined)" @input="updateParam('address', $event === '' ? undefined : $event)" />
      </label>
      <label v-if="operation === 'read_memory'" class="pilot-field">
        <span>读取字节数</span><NumericInput integer :value="(params.size as number | undefined)" @input="updateParam('size', $event === '' ? undefined : $event)" />
      </label>
      <label v-if="operation === 'write_memory'" class="pilot-field">
        <span>写入字节（十进制）</span><DecimalListInput :value="params.data" @change="(value) => updateParam('data', value)" />
      </label>
      <label v-if="['read_register', 'write_register'].includes(operation)" class="pilot-field">
        <span>寄存器编号（十进制）</span><NumericInput integer :value="(params.register as number | undefined)" @input="updateParam('register', $event === '' ? undefined : $event)" />
      </label>
      <label v-if="operation === 'write_register'" class="pilot-field">
        <span>写入值（十进制）</span><NumericInput :value="(params.value as number | string | undefined)" @input="updateParam('value', $event === '' ? undefined : $event)" />
      </label>
    </template>

    <template v-if="protocol === 'carvera'">
      <template v-for="spec in carveraParamSpecs[operation] || []" :key="spec.key">
        <label v-if="spec.number" class="pilot-field">
          <span>{{ spec.label }}<b v-if="spec.required" class="req-star"> *</b></span>
          <NumericInput :value="(params[spec.key] as number | undefined)" @input="updateNumberParam(spec.key, $event)" />
        </label>
        <label v-else-if="spec.bool" class="pilot-field">
          <span>{{ spec.label }}</span>
          <select :value="String(params[spec.key] === true || (params[spec.key] === undefined && spec.boolDefault) ? 1 : 0)" @change="updateParam(spec.key, inputValue($event) === '1')">
            <option value="1">是</option><option value="0">否</option>
          </select>
        </label>
        <label v-else-if="spec.options" class="pilot-field">
          <span>{{ spec.label }}</span>
          <select :value="String(params[spec.key] ?? spec.options[0].value)" @change="updateParam(spec.key, inputValue($event))">
            <option v-for="option in spec.options" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </label>
        <label v-else class="pilot-field">
          <span>{{ spec.label }}</span>
          <span v-if="spec.localPicker && !hubMode.enabled" class="local-pick-wrap">
            <input :value="String(params[spec.key] ?? '')" @input="updateParam(spec.key, inputValue($event))">
            <button type="button" class="pilot-secondary-button local-pick-btn" @click="openPicker(spec)">浏览…</button>
          </span>
          <input
            v-else
            :list="spec.picker ? 'carvera-file-options' : undefined"
            :value="String(params[spec.key] ?? '')"
            @focus="spec.picker && onCarveraPickerFocus(spec.picker, $event)"
            @input="updateParam(spec.key, inputValue($event))"
          >
          <small v-if="spec.localPicker && hubMode.enabled" class="pilot-field-hint">填各终端电脑上的文件路径（流程在终端本机执行，不在 Hub 服务器上读取）。</small>
        </label>
      </template>
      <label v-for="key in extraCarveraParamKeys" :key="`extra-${key}`" class="pilot-field">
        <span>{{ key }}（参数）</span>
        <JsonField v-if="params[key] === null || typeof params[key] === 'object'" :value="params[key]" @change="(value) => updateParam(key, value)" />
        <select v-else-if="typeof params[key] === 'boolean'" :value="params[key] ? '1' : '0'" @change="updateParam(key, inputValue($event) === '1')">
          <option value="1">是</option><option value="0">否</option>
        </select>
        <NumericInput v-else-if="isNumericExtra(key)" :value="(params[key] as number | undefined)" @input="setExtraNumberParam(key, $event)" />
        <input v-else :value="String(params[key] ?? '')" @input="updateParam(key, inputValue($event))">
      </label>
      <label v-if="operation === 'list_files'" class="pilot-field">
        <span>详细列表</span>
        <select :value="String(params.detailed === false ? 0 : 1)" @change="updateParam('detailed', inputValue($event) === '1')">
          <option value="1">是（含大小与日期）</option><option value="0">否（仅名称）</option>
        </select>
      </label>
    </template>

    <label v-if="!['modbus', 'jlink', 'carvera'].includes(protocol || '')" class="pilot-field">
      <span>操作参数（十进制 JSON）</span>
      <JsonField :value="params" @change="(value) => update({ params: value })" />
    </label>
    <label class="pilot-field"><span>结果保存为</span><input :value="String(action.save_as ?? '')" @input="update({ save_as: inputValue($event) })"></label>
  </template>

  <template v-if="action.type === 'read_signals'">
    <SignalSelector
      :comm="String(comm || protocol || '')"
      :protocol="protocol"
      :value="selectedSignals"
      @change="(keys: string[]) => update({ signals: keys })"
    />
    <small class="pilot-field-hint">
      执行到这里时按来源查询设备（status / diagnose / 自定义指令，同一来源只查一次），值写入 ${signals.键名}。
      后面的断言、条件、设置变量都可以从「＋变量」下拉里直接选择；机械坐标/工件坐标每个轴是一个信号。
    </small>
  </template>

  <template v-if="action.type === 'set'">
    <label class="pilot-field"><span>变量名</span><input :value="String(action.variable ?? '')" @input="update({ variable: inputValue($event) })"></label>
    <label class="pilot-field">
      <span>数值 / 文本 / JSON数组（如 [0,50,100]）/ ${变量}</span>
      <span class="pilot-token-wrap">
        <input :value="action.value !== null && typeof action.value === 'object' ? JSON.stringify(action.value) : String(action.value ?? '')" @input="setVarValue" @change="commitVarValue">
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ value: token })" />
      </span>
      <small class="pilot-field-hint">配位置序列时直接写 [0,50,100] 数组；foreach 循环里引用其中的第 i 个用 ${变量名.i}（如 ${pos_list.1}）。</small>
    </label>
    <label class="pilot-checkbox">
      <input type="checkbox" :checked="action.append === true" @change="update({ append: ($event.target as HTMLInputElement).checked ? true : undefined })">
      <span>追加到数组末尾（append，循环收集测量数据用）</span>
    </label>
  </template>

  <template v-if="action.type === 'foreach'">
    <div class="pilot-field-grid">
      <label class="pilot-field">
        <span>循环变量名</span>
        <input :value="String(action.variable ?? 'item')" placeholder="item" @input="update({ variable: inputValue($event) })">
      </label>
      <label class="pilot-field">
        <span>下标变量名（可选）</span>
        <input :value="String(action.index_var ?? '')" placeholder="如 idx（从 0 开始）" @input="update({ index_var: inputValue($event) || undefined })">
      </label>
    </div>
    <label class="pilot-field">
      <span>遍历的点位列表（逗号分隔位置，或 ${数组变量}）</span>
      <input
        :value="foreachDraft"
        placeholder="0, 50, 100, 150 或 ${pos_list}"
        @focus="onForeachItemsFocus"
        @input="setForeachItems"
        @blur="commitForeachItems"
      >
      <small class="pilot-field-hint">循环体内用 ${循环变量名}（如 ${pos}）取当前位置值；循环变量改这里不影响点位内容。</small>
    </label>
    <label class="pilot-field">
      <span>循环体动作（按点位逐个执行）</span>
      <ForeachActionsEditor
        :actions="foreachActions"
        :protocol="protocol"
        :comm="comm"
        :simple="simple"
        @change="(actions) => update({ actions })"
      />
    </label>
  </template>

  <template v-if="action.type === 'manual_jog'">
    <label class="pilot-field">
      <span>弹窗提示文字</span>
      <input :value="String(action.message ?? '')" placeholder="请手动点动调整工装/光栅位置，完成后点继续" @input="update({ message: inputValue($event) })">
    </label>
    <label class="pilot-field">
      <span>详细说明（折叠显示，可选）</span>
      <input :value="String(action.detail ?? '')" placeholder="给员工看的补充说明（可选）" @input="update({ detail: inputValue($event) || undefined })">
    </label>
    <div class="pilot-field-grid">
      <div class="pilot-field">
        <span>允许点动的轴</span>
        <span class="pilot-field-hint" style="display:flex;flex-wrap:wrap;gap:10px;padding-top:4px">
          <label v-for="ax in ['X','Y','Z','A']" :key="ax" style="display:inline-flex;align-items:center;gap:3px;color:var(--text)">
            <input type="checkbox" :checked="(Array.isArray(action.axes) ? action.axes : ['X','Y','Z']).includes(ax)" @change="toggleJogAxis(ax, ($event.target as HTMLInputElement).checked)"> {{ ax }}
          </label>
        </span>
      </div>
      <label class="pilot-field"><span>默认点动步距 mm（0.01~50）</span><NumericInput :value="(action.step as number | undefined)" placeholder="1" @input="updateActionNumber('step', $event)" /></label>
      <label class="pilot-field"><span>默认点动进给 mm/min</span><NumericInput :value="(action.feed as number | undefined)" placeholder="600" @input="updateActionNumber('feed', $event)" /></label>
      <label class="pilot-field">
        <span>光栅尺通讯项（可选）</span>
        <input :value="String(action.grating_comm ?? '')" placeholder="如 sad350；填写后弹窗显示光栅读数与清零按钮" @input="update({ grating_comm: inputValue($event) || undefined })">
        <small class="pilot-field-hint">留空不显示光栅区；填 sad350 后按下方的光栅通道显示读数与清零。</small>
      </label>
      <label class="pilot-field">
        <span>光栅尺显示通道</span>
        <select :value="String(action.grating_axis || 'X')" @change="update({ grating_axis: inputValue($event) === 'X' ? undefined : inputValue($event) })">
          <option value="X">X 通道（默认）</option>
          <option value="Y">Y 通道</option>
          <option value="Z">Z 通道</option>
          <option value="U">U 通道</option>
          <option value="W">W 通道</option>
        </select>
        <small class="pilot-field-hint">控制弹窗内光栅实时读数与【清零】按钮作用的读数器通道。</small>
      </label>
    </div>
  </template>

  <template v-if="action.type === 'calc'">
    <div class="pilot-field-grid">
      <label class="pilot-field">
        <span>保存为变量</span>
        <input :value="String(action.variable ?? '')" placeholder="calc_result" spellcheck="false" autocomplete="off" @input="update({ variable: inputValue($event) })">
        <small class="pilot-field-hint">计算结果是数值，后面的动作用 ${变量名} 引用。</small>
      </label>
      <label class="pilot-field">
        <span>计算表达式</span>
        <span class="pilot-token-wrap">
          <input class="mono" :value="String(action.expression ?? '')" placeholder="abs(${a} - ${b})" spellcheck="false" autocomplete="off" @input="update({ expression: inputValue($event) })">
          <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ expression: tokenValue(action.expression, token) })" />
        </span>
        <small class="pilot-field-hint">支持 + - * / // % **、括号和 abs / min / max / round / sqrt；变量写成 ${变量名}，例如极差用 max(${a}, ${b}) - min(${a}, ${b})。</small>
      </label>
    </div>
  </template>

  <template v-if="action.type === 'print'">
    <label class="pilot-field">
      <span>变量 / 表达式</span>
      <span class="pilot-token-wrap">
        <input :value="String(action.value ?? '')" @input="update({ value: inputValue($event) })">
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ value: token })" />
      </span>
      <small class="pilot-field-hint">填 ${变量名}（如 ${version}、${last_response.state}）或变量路径（version）；也可以写“状态=${state}”这样的混排文本。变量不存在时会明确提示“未定义的变量”。</small>
      <small class="pilot-field-hint">打印不影响判定，结果随测试项保存：单步调试弹窗的“打印输出”和报告里都能看到。想看断言时的值，把打印放在断言<b>之前</b>——断言失败会中断后面的动作。</small>
    </label>
    <label class="pilot-field">
      <span>显示名（可选）</span>
      <input :value="String(action.label ?? '')" maxlength="64" placeholder="不填则显示表达式本身" @input="update({ label: inputValue($event) })">
    </label>
  </template>

  <template v-if="action.type === 'extract'">
    <label class="pilot-field">
      <span>要查找的文本</span>
      <span class="pilot-token-wrap">
        <input :value="String(action.source ?? '')" spellcheck="false" autocomplete="off" @input="update({ source: inputValue($event) })">
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ source: token })" />
      </span>
      <small class="pilot-field-hint">填 ${变量名}（如 ${response}，即上一个动作“响应保存为”的变量）或混排文本；在这个文本里查找下面的正则。</small>
    </label>
    <div class="pilot-field-grid">
      <label class="pilot-field">
        <span>正则表达式</span>
        <input class="mono" :value="String(action.pattern ?? '')" placeholder="V([\d.]+)" spellcheck="false" autocomplete="off" @input="update({ pattern: inputValue($event) })">
        <small class="pilot-field-hint">取第 1 个圆括号里的内容；正则里没有圆括号时取整个匹配。</small>
      </label>
      <label class="pilot-field">
        <span>保存为变量</span>
        <input :value="String(action.variable ?? '')" placeholder="voltage" spellcheck="false" autocomplete="off" @input="update({ variable: inputValue($event) })">
        <small class="pilot-field-hint">后面的动作用 ${变量名} 取这个值。</small>
      </label>
    </div>
    <div class="pilot-field-grid">
      <label class="pilot-field">
        <span>捕获组（可选）</span>
        <input :value="String(action.group ?? '')" placeholder="留空 = 第 1 个" spellcheck="false" autocomplete="off" @input="setExtractGroup($event)">
        <small class="pilot-field-hint">序号（0 = 整个匹配）或命名捕获组的名字。</small>
      </label>
      <label class="pilot-field">
        <span>存为</span>
        <select :value="String(action.value_type || 'auto')" @change="setExtractValueType(inputValue($event))">
          <option value="auto">自动（是数字就转数值）</option>
          <option value="number">数值（不是数字就判失败）</option>
          <option value="text">文本（保持原样）</option>
        </select>
        <small class="pilot-field-hint">纯数字的编号（如 007）要保留原样时选“文本”。</small>
      </label>
    </div>
    <label class="pilot-field">
      <span>没匹配到时存（可选）</span>
      <input :value="String(action.default ?? '')" placeholder="不填 = 没匹配到判失败" @input="setExtractDefault($event)" @change="commitExtractDefault($event)">
      <small class="pilot-field-hint">提数失败会中断后面的动作；想看那一刻设备回了什么，在本动作前面加一个「打印变量」。</small>
    </label>
  </template>

  <template v-if="action.type === 'assert'">
    <label class="pilot-field">
      <span>检查项名称（可选）</span>
      <input :value="String(action.label ?? '')" placeholder="如：导程斜率 s0 / 最大误差 / 光栅单位" @input="update({ label: inputValue($event) || undefined })" />
      <small class="pilot-field-hint">填了会显示在报告的断言明细里并作为分组依据；不填则显示失败提示或判定条件。</small>
    </label>
    <AssertionFields :value="assertion" :protocol="protocol" :comm="comm" @change="(value) => emit('change', { ...value, type: 'assert' })" />
  </template>

  <label v-if="action.type === 'sleep'" class="pilot-field">
    <span>延时 ms</span>
    <NumericInput placeholder="500" :value="(action.duration_ms as number | undefined)" @input="updateActionNumber('duration_ms', $event)" />
  </label>

  <template v-if="action.type === 'confirm'">
    <label class="pilot-field">
      <span>弹窗提示文字</span>
      <span class="pilot-token-wrap">
        <textarea rows="2" :value="String(action.message ?? '')" placeholder="如：红灯已亮、蜂鸣器已响，请目视确认后点击继续" @input="update({ message: inputValue($event) })" />
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ message: tokenValue(action.message, token) })" />
      </span>
      <small class="pilot-field-hint">运行到这一步时执行台弹窗并暂停，员工点「确认继续」才执行后面的动作；弹窗里也可以直接终止测试。文字里可以写 ${变量名}，弹窗显示当时的值（如“电压 ${voltage} V，请对照仪表确认”）。</small>
    </label>
    <label class="pilot-field">
      <span>折叠详细说明（可选，弹窗默认收起）</span>
      <textarea rows="2" :value="String(action.detail ?? '')" placeholder="原长解释/注意事项写这里，弹窗里默认折叠，员工点开「查看详细说明」才显示" @input="update({ detail: inputValue($event) || undefined })" />
    </label>
    <label class="pilot-field">
      <span>超时 ms（可选）</span>
      <NumericInput integer :value="(action.timeout_ms as number | undefined)" placeholder="留空 = 一直等" @input="setInteractionTimeout($event)" />
      <small class="pilot-field-hint">配置后员工超时未确认，本测试项按失败处理；等待时间不计入测试项自身的超时限制。</small>
    </label>
  </template>

  <template v-if="action.type === 'input'">
    <label class="pilot-field">
      <span>弹窗提示文字</span>
      <span class="pilot-token-wrap">
        <textarea rows="2" :value="String(action.message ?? '')" placeholder="如：请输入外部仪表读到的电压值" @input="update({ message: inputValue($event) })" />
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ message: tokenValue(action.message, token) })" />
      </span>
      <small class="pilot-field-hint">运行到这一步时执行台弹窗并暂停，员工填数提交后才继续；文字里可以写 ${变量名} 显示当时的值。</small>
    </label>
    <label class="pilot-field">
      <span>折叠详细说明（可选，弹窗默认收起）</span>
      <textarea rows="2" :value="String(action.detail ?? '')" placeholder="原长解释/填写说明写这里，弹窗里默认折叠，员工点开「查看详细说明」才显示" @input="update({ detail: inputValue($event) || undefined })" />
    </label>
    <label class="pilot-field">
      <span>弹窗形式</span>
      <select :value="String(action.input_mode || 'auto')" @change="setInputMode($event)">
        <option value="auto">自动判断</option>
        <option value="yes_no">是 / 否 按钮</option>
        <option value="number">数值输入框</option>
        <option value="text">文本输入框（支持字母数字编号）</option>
      </select>
      <small class="pilot-field-hint">{{ inputModeHint }}</small>
    </label>
    <div class="pilot-field-grid">
      <label class="pilot-field">
        <span>保存为变量</span>
        <input :value="String(action.variable ?? '')" placeholder="manual_value" spellcheck="false" autocomplete="off" @input="update({ variable: inputValue($event) })">
        <small class="pilot-field-hint">后面的动作用 ${变量名} 取这个值。</small>
      </label>
      <label class="pilot-field">
        <span>单位（可选）</span>
        <input :value="String(action.unit ?? '')" placeholder="V" @input="update({ unit: inputValue($event) })">
      </label>
    </div>
    <div class="pilot-field-grid">
      <label class="pilot-field">
        <span>最小值（可选）</span>
        <NumericInput :value="(action.min as number | undefined)" placeholder="不限制" @input="setInputBound('min', $event)" />
      </label>
      <label class="pilot-field">
        <span>最大值（可选）</span>
        <NumericInput :value="(action.max as number | undefined)" placeholder="不限制" @input="setInputBound('max', $event)" />
        <small class="pilot-field-hint">填了范围时，超出范围的输入不允许提交，需修改后重填。</small>
      </label>
    </div>
    <label class="pilot-field">
      <span>下发给下位机（可选）</span>
      <span class="pilot-token-wrap">
        <textarea rows="2" :value="String(action.send_data ?? '')" placeholder="如 AT+CAL=${manual_value}；留空 = 只存变量不下发" @input="setInputSendData($event)" />
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ send_data: tokenValue(action.send_data, token) })" />
      </span>
      <small class="pilot-field-hint">员工提交后把这条命令按本测试项的通讯项下发，${} 替换成输入的数值（也可引用其他变量）。需要十进制打包等复杂下发时，改用后面的「仅发送」动作。</small>
    </label>
    <label class="pilot-field">
      <span>超时 ms（可选）</span>
      <NumericInput integer :value="(action.timeout_ms as number | undefined)" placeholder="留空 = 一直等" @input="setInteractionTimeout($event)" />
      <small class="pilot-field-hint">配置后员工超时未输入，本测试项按失败处理。</small>
    </label>
    <label class="pilot-checkbox">
      <input
        type="checkbox"
        :checked="action.optional_if_set === true"
        @change="update({ optional_if_set: ($event.target as HTMLInputElement).checked ? true : undefined })"
      >
      变量已有值时跳过弹窗（自动取值优先）
    </label>
    <small class="pilot-field-hint">勾选后，如果前序动作（如文本提数）已经给这个变量赋了非空值就直接使用、不弹窗；变量为空或不存在时才让员工输入。</small>
  </template>

  <template v-if="action.type === 'camera_view'">
    <label class="pilot-field">
      <span>弹窗提示文字</span>
      <span class="pilot-token-wrap">
        <textarea rows="2" :value="String(action.message ?? '')" placeholder="如：请观察摄像头实时画面：四角无虚焦、无污点后点确认" @input="update({ message: inputValue($event) })" />
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ message: tokenValue(action.message, token) })" />
      </span>
      <small class="pilot-field-hint">运行到这一步时执行台弹窗显示设备摄像头实时画面并暂停，员工看完点「确认」才执行后面的动作；弹窗里也可以直接终止测试。文字里可以写 ${变量名} 显示当时的值。</small>
    </label>
    <label class="pilot-field">
      <span>设备 IP（可选）</span>
      <span class="pilot-token-wrap">
        <input :value="String(action.host ?? '')" placeholder="留空 = 自动发现（通讯项 WiFi 地址 → 局域网广播）" spellcheck="false" autocomplete="off" @input="update({ host: inputValue($event) })">
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ host: tokenValue(action.host, token) })" />
      </span>
      <small class="pilot-field-hint">摄像头画面走设备的 WiFi 通道（ws://IP:82/ws_video），与本测试项的串口/仿真通讯互不影响。通讯项是内置仿真或取不到 IP 时，弹窗显示占位画面/提示，不会卡住流程。</small>
    </label>
    <label class="pilot-field">
      <span>算法判定建议 profile（可选，仅供参考）</span>
      <input :value="String(action.inspect ?? '')" placeholder="留空不显示算法建议；如 a1s_cam_1_clear ~ a1s_cam_6_chart" spellcheck="false" autocomplete="off" @input="update({ inspect: inputValue($event) })">
      <small class="pilot-field-hint">填了 profile 名后，实时画面弹窗下方会周期性用当前已拉到的帧计算算法建议与各项依据供员工参考；原确认与后续 是/否 人工判定流程完全不变，确认后保存的第 6 张等照片照常上传 Hub。</small>
    </label>
    <label class="pilot-field">
      <span>超时 ms（可选）</span>
      <NumericInput integer :value="(action.timeout_ms as number | undefined)" placeholder="留空 = 一直等" @input="setInteractionTimeout($event)" />
      <small class="pilot-field-hint">配置后员工超时未确认，本测试项按失败处理；等待时间不计入测试项自身的超时限制。</small>
    </label>
  </template>

  <template v-if="action.type === 'flash'">
    <label class="pilot-field">
      <span>固件</span>
      <span class="pilot-token-wrap">
        <input
          list="pilot-firmware-options"
          :placeholder="firmware.length ? '选择或输入固件名称' : (hubMode.enabled ? '固件仓库为空，请先在「固件仓库」上传并释放' : '固件仓为空，请先在“固件烧录”页面登记')"
          :value="String(action.firmware ?? '')"
          @input="update({ firmware: inputValue($event) })"
        >
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ firmware: token })" />
      </span>
      <datalist id="pilot-firmware-options">
        <option v-for="item in firmware.filter((entry) => entry.active)" :key="item.id" :value="item.name">v{{ item.version || "?" }} · {{ item.product_model || "通用" }} · 当前版本</option>
        <option v-for="item in firmware.filter((entry) => !entry.active)" :key="item.id" :value="`${item.name}@${item.version}`">v{{ item.version || "?" }} · {{ item.product_model || "通用" }} · 钉住此历史版本</option>
      </datalist>
      <small class="pilot-field-hint">裸固件名 = 一直烧当前版本（登记新版本自动跟上）；要锁死某版就选「钉住此历史版本」（存成 名称@版本）。候选来自{{ hubMode.enabled ? "控制台「固件仓库」" : "“固件烧录”页的固件仓" }}；也可填 ${变量} 在运行时解析。</small>
    </label>
    <label class="pilot-field">
      <span>烧录通道（可选）</span>
      <select :value="String(action.flasher ?? '')" @change="updateFlasher($event)">
        <option value="">默认通道</option>
        <option v-for="profile in flashProfiles" :key="profile.name" :value="profile.name">
          {{ profile.name }} · {{ backendLabels[profile.backend] || profile.backend }}
        </option>
      </select>
      <small class="pilot-field-hint">
        {{ flashProfiles.length ? "通道在固件烧录页维护（烧录方式与器件参数，不含串口）；不选走默认通道。" : (hubMode.enabled ? "烧录通道是各终端本机的设置：控制台上不选，各终端执行时用自己配置的默认通道。" : "尚无烧录通道：到固件烧录页新增，或留空用默认配置。") }}
      </small>
    </label>
    <label class="pilot-field">
      <span>串口（可选）</span>
      <input :value="String(action.serialport ?? '')" placeholder="如 COM5；留空 = 用通道里保存的串口" @input="updateSerialPort($event)">
      <small class="pilot-field-hint">烧录通道默认不绑定串口；这里填本机实际串口（如 COM5），烧录时会覆盖通道配置。</small>
    </label>
    <label v-if="!simple || action.variables" class="pilot-field">
      <span>烧录变量（可选）</span>
      <textarea rows="2" spellcheck="false" :value="flashVariablesText" placeholder="一行一个：名称=值，如 slot=1" @input="setFlashVariables($event)"></textarea>
      <small class="pilot-field-hint">传给烧录后端的附加变量：external_tool 命令模板里用 ${变量名} 引用（命令模板在烧录通道里配置）；值里也可以写 ${流程变量}，烧录时先按流程变量求值再下发。</small>
    </label>
    <div class="pilot-field-grid">
      <label class="pilot-field"><span>目标槽位（可选）</span><input :value="String(action.target ?? '')" @input="update({ target: inputValue($event) })"></label>
      <label class="pilot-field">
        <span>结果保存为</span>
        <input :value="String(action.save_as ?? '')" @input="update({ save_as: inputValue($event) })">
        <small class="pilot-field-hint">保存烧录结果，可断言 ${变量.ok} 判定烧录是否成功</small>
      </label>
    </div>
    <div v-if="!simple || flashOptionsCustomized" class="pilot-field-grid">
      <label class="pilot-field">
        <span>烧录超时 ms（留空自动）</span>
        <NumericInput integer :value="((action.options as Record<string, unknown>)?.timeout_ms as number | undefined)" placeholder="留空 = 按固件大小自动估算" @input="setFlashTimeout($event)" />
      </label>
      <label v-for="key in ['erase', 'verify', 'reset']" :key="key" class="pilot-field">
        <span>{{ { erase: '烧录前擦除', verify: '烧录后校验', reset: '烧录后复位' }[key] }}</span>
        <select
          :value="String(((action.options || {}) as Record<string, unknown>)[key] ?? true)"
          @change="update({ options: { ...((action.options || {}) as Record<string, unknown>), [key]: inputValue($event) === 'true' } })"
        >
          <option value="true">是</option><option value="false">否</option>
        </select>
      </label>
    </div>
  </template>

  <template v-if="action.type === 'ble_provision'">
    <label class="pilot-field">
      <span>WiFi 名称（SSID）</span>
      <span class="pilot-token-wrap">
        <input :value="String(action.ssid ?? '')" placeholder="设备要连的热点名，支持 ${wifi_ssid} 变量" spellcheck="false" autocomplete="off" @input="update({ ssid: inputValue($event) })">
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ ssid: tokenValue(action.ssid, token) })" />
      </span>
      <small class="pilot-field-hint">按规约经蓝牙安全协商后加密下发到设备；最长 32 字节。</small>
    </label>
    <label class="pilot-field">
      <span>WiFi 密码（可选）</span>
      <span class="pilot-token-wrap">
        <input :value="String(action.password ?? '')" placeholder="开放网络留空" spellcheck="false" autocomplete="off" @input="update({ password: inputValue($event) })">
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ password: tokenValue(action.password, token) })" />
      </span>
      <small class="pilot-field-hint">密码错误时报「四次握手超时/握手超时」，SSID 不存在时报「未找到 AP」，都按失败处理。</small>
    </label>
    <div class="pilot-field-grid">
      <label class="pilot-field">
        <span>设备名（可选）</span>
        <input :value="String(action.device_name ?? '')" placeholder="如 MK_XXXX；留空 = 自动扫描" spellcheck="false" autocomplete="off" @input="update({ device_name: inputValue($event) })">
      </label>
      <label class="pilot-field">
        <span>设备 MAC（可选）</span>
        <input :value="String(action.device_address ?? '')" placeholder="如 AA:BB:CC:DD:EE:FF" spellcheck="false" autocomplete="off" @input="update({ device_address: inputValue($event) })">
      </label>
    </div>
    <small class="pilot-field-hint">设备名/MAC 都留空时自动扫描并取信号最强的 Makera 设备（蓝牙名前缀 MK_ 或 MAKERA_Z1_）；填 MAC 时跳过扫描直接连接。配网结果保存到下面变量，可断言 ${变量.ok}、${变量.sta_conn_text}。</small>
    <div class="pilot-field-grid">
      <label class="pilot-field">
        <span>结果保存为</span>
        <input :value="String(action.save_as ?? '')" @input="update({ save_as: inputValue($event) })">
        <small class="pilot-field-hint">保存配网结果，可断言 ${变量.ok} 判定是否配网成功</small>
      </label>
      <label class="pilot-field">
        <span>附带 WiFi 列表</span>
        <select
          :value="String(((action.options || {}) as Record<string, unknown>).wifi_list ?? false)"
          @change="update({ options: { ...((action.options || {}) as Record<string, unknown>), wifi_list: inputValue($event) === 'true' } })"
        >
          <option value="false">不获取</option><option value="true">顺带返回</option>
        </select>
        <small class="pilot-field-hint">开启后结果里有 ${变量.wifi_list}（设备扫到的热点），获取失败不拦配网。</small>
      </label>
    </div>
    <div class="pilot-field-grid">
      <label v-for="stage in [
        ['scan_timeout_ms', '扫描超时 ms'],
        ['connect_timeout_ms', '蓝牙连接超时 ms'],
        ['negotiate_timeout_ms', '安全协商超时 ms'],
        ['status_timeout_ms', '等待连上 WiFi ms'],
      ]" :key="stage[0]" class="pilot-field">
        <span>{{ stage[1] }}</span>
        <NumericInput
          integer
          :value="(((action.options || {}) as Record<string, unknown>)[stage[0]] as number | undefined)"
          :placeholder="String(bleTimeoutDefaults[stage[0]])"
          @input="setBleTimeout(stage[0], $event)"
        />
      </label>
    </div>
    <small class="pilot-field-hint">总耗时受测试项超时限制：各阶段超时之和超过测试项时限时，按测试项时限提前判失败。</small>
  </template>

  <template v-if="action.type === 'probe_alloc'">
    <label class="pilot-field">
      <span>SN 来源</span>
      <span class="pilot-token-wrap">
        <input :value="String(action.source ?? '${sn}')" placeholder="${sn}" spellcheck="false" autocomplete="off" @input="update({ source: inputValue($event) })">
        <VariablePicker :protocol="protocol" :comm="comm" @pick="(token: string) => update({ source: tokenValue(action.source, token) })" />
      </span>
      <small class="pilot-field-hint">取该值去掉首尾空白后的后 6 位，随机去掉其中一个「0」得到 5 位候选地址（1~65535，且低/高字节不含 0x0A/0x0D 串口截断字节）。</small>
    </label>
    <div class="pilot-field-grid">
      <label class="pilot-field">
        <span>地址存入变量</span>
        <input :value="String(action.variable ?? '')" placeholder="wp_code" @input="update({ variable: inputValue($event) })">
      </label>
      <label class="pilot-field">
        <span>分配详情保存为（可选）</span>
        <input :value="String(action.save_as ?? '')" placeholder="wp_alloc" @input="update({ save_as: inputValue($event) })">
      </label>
    </div>
    <small class="pilot-field-hint">同一 SN 复用首次分配（返测不换地址）；新 SN 随机挑未被其它机器占用的候选，台账记在本机数据库（同机多工位防重复，跨终端不共享）。候选全被占用才共用并在 ${变量.shared_with} 带出对方 SN；推不出候选时存空串，交给后续人工输入兜底。详情见 ${变量.summary}。</small>
  </template>
</template>


<style scoped>
/* 旧版 encoding 提示条：淡黄底，说明它与通讯配置的优先级关系 */
.transfer-note { margin: -4px 0 10px; padding: 7px 9px; border-radius: 6px; color: var(--text-2); background: var(--warning-soft); font-size: 10.5px; line-height: 1.6; }
.transfer-note .text-button { font-size: 10.5px; }
</style>
