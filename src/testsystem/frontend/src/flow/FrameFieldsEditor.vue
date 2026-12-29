<script setup lang="ts">
/**
 * 结构化帧的字段表编辑：每个字段选类型（数值 / HEX 字节 / 自动校验 / 自动长度），填十进制数值或 ${变量}，
 * 可设字节序与缩放；可上下调整顺序。下方实时显示转换结果——十六进制预览由后端按同一套规则试算，
 * 与实际发送的字节一致。
 */
import { computed, onUnmounted, reactive, ref, watch } from "vue";
import NumericInput from "../components/NumericInput.vue";
import { api } from "../lib/api";
import { byteOrderOptions, checksumOptions, frameTypeOptions } from "../lib/constants";
import type { FrameField, FrameSpec } from "../lib/types";

const props = defineProps<{ modelValue: FrameSpec }>();
const emit = defineEmits<{ "update:modelValue": [frame: FrameSpec] }>();

const fields = computed<FrameField[]>(() => props.modelValue?.fields || []);

const isNumeric = (type: string) => !["hex", "checksum", "length"].includes(type);

/** 新字段的初始参数：数值 / HEX 给示例值，校验与长度默认从第 0 字节算起。 */
function fieldDefaults(type: string): FrameField {
  if (type === "hex") return { type, value: "AA 55" };
  if (type === "checksum") return { type, algorithm: "sum8", byte_order: "big", from: 0 };
  if (type === "length") return { type, from: 0 };
  return { type, value: 0, byte_order: "big", scale: 1 };
}

function replace(next: FrameField[]) {
  emit("update:modelValue", { ...(props.modelValue || {}), fields: next });
}

function updateField(index: number, patch: Partial<FrameField>) {
  replace(fields.value.map((field, i) => (i === index ? { ...field, ...patch } : field)));
}

function changeType(index: number, event: Event) {
  replace(fields.value.map((field, i) => (i === index ? fieldDefaults((event.target as HTMLSelectElement).value) : field)));
}

/** 数值 / HEX 输入：输入时保留原文，失焦（change）才把纯十进制数字存为数值。 */
function setValue(index: number, event: Event) {
  updateField(index, { value: (event.target as HTMLInputElement).value });
}

function commitValue(index: number, event: Event) {
  const text = (event.target as HTMLInputElement).value;
  const trimmed = text.trim();
  updateField(index, { value: /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/.test(trimmed) ? Number(trimmed) : text });
}

function setNumber(index: number, key: "scale" | "from", value: number | "") {
  updateField(index, { [key]: value === "" ? undefined : value } as Partial<FrameField>);
}

/** 示例值输入框的标题：示例值：${变量名}。 */
function sampleLabel(name: string): string {
  return `示例值：\${${name}}`;
}

function addField() {
  replace([...fields.value, fieldDefaults("uint8")]);
}

function moveField(index: number, direction: -1 | 1) {
  const next = [...fields.value];
  [next[index + direction], next[index]] = [next[index], next[index + direction]];
  replace(next);
}

function removeField(index: number) {
  replace(fields.value.filter((_, i) => i !== index));
}

// ---------- 十六进制预览（防抖后请求后端试算） ----------

const PLACEHOLDER = /\$\{([^{}]+)\}/g;
/** 字段表里引用到的变量名（去重、保持出现顺序）。 */
const variableNames = computed(() => {
  const names: string[] = [];
  fields.value.forEach((field) => {
    for (const match of String(field.value ?? "").matchAll(PLACEHOLDER)) {
      if (!names.includes(match[1].trim())) names.push(match[1].trim());
    }
  });
  return names;
});
/** 变量的示例值：新出现的变量预填 1，预览按示例值计算，运行时换成实际变量值。 */
const samples = reactive<Record<string, string>>({});
watch(variableNames, (names) => {
  Object.keys(samples).forEach((name) => { if (!names.includes(name)) delete samples[name]; });
  names.forEach((name) => { if (samples[name] === undefined) samples[name] = "1"; });
}, { immediate: true });

const preview = ref<{ hex: string; length: number; error: string } | null>(null);
let timer = 0;
let requestSeq = 0;

async function fetchPreview() {
  const seq = ++requestSeq;
  const variables: Record<string, unknown> = {};
  variableNames.value.forEach((name) => {
    const text = samples[name].trim();
    variables[name] = /^-?(?:\d+(?:\.\d*)?|\.\d+)$/.test(text) ? Number(text) : text;
  });
  try {
    const result = await api<{ hex: string; length: number; error: string }>("/api/comm/frame-preview", {
      method: "POST", body: { frame: JSON.parse(JSON.stringify(props.modelValue || { fields: [] })), variables },
    });
    if (seq === requestSeq) preview.value = result;
  } catch (error) {
    // 预览的错误直接显示在预览区（边输入边试算，不弹提示免得刷屏）
    if (seq === requestSeq) preview.value = { hex: "", length: 0, error: (error as Error).message };
  }
}

watch([() => JSON.stringify(props.modelValue), () => JSON.stringify(samples)], () => {
  window.clearTimeout(timer);
  timer = window.setTimeout(fetchPreview, 300);
}, { immediate: true });
onUnmounted(() => window.clearTimeout(timer));
</script>

<template>
  <div class="frame-editor">
    <div class="frame-section-title">
      <strong>字段表（从上到下依次拼成一条帧）</strong>
      <button type="button" class="pilot-secondary-button" @click="addField">+ 添加字段</button>
    </div>
    <p v-if="!fields.length" class="frame-empty">还没有字段。例如：HEX 字节 <code>AA 55</code> 作帧头 → uint8 命令 → int16 电压（缩放 10）→ 校验（自动）。</p>
    <div v-for="(field, index) in fields" :key="index" class="frame-row">
      <div class="frame-row-head">
        <span>字段 {{ index + 1 }}</span>
        <div>
          <button type="button" title="上移" :disabled="index === 0" @click="moveField(index, -1)">↑</button>
          <button type="button" title="下移" :disabled="index === fields.length - 1" @click="moveField(index, 1)">↓</button>
          <button type="button" title="删除字段" @click="removeField(index)">×</button>
        </div>
      </div>
      <div class="frame-grid">
        <label class="pilot-field">
          <span>类型</span>
          <select :value="field.type" @change="changeType(index, $event)">
            <option v-for="option in frameTypeOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </label>
        <label v-if="field.type === 'checksum'" class="pilot-field">
          <span>校验算法</span>
          <select :value="String(field.algorithm || 'sum8')" @change="updateField(index, { algorithm: ($event.target as HTMLSelectElement).value })">
            <option v-for="option in checksumOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </label>
        <label v-if="!['checksum', 'length'].includes(field.type)" class="pilot-field frame-value">
          <span>{{ field.type === 'hex' ? 'HEX 字节' : '十进制数值 / ${变量}' }}</span>
          <input
            :value="String(field.value ?? '')"
            :inputmode="field.type === 'hex' ? 'text' : 'decimal'"
            :placeholder="field.type === 'hex' ? '如 AA 55' : '如 12.3 或 ${voltage}'"
            @input="setValue(index, $event)"
            @change="commitValue(index, $event)"
          >
        </label>
        <label v-if="field.type !== 'hex' && field.type !== 'length'" class="pilot-field">
          <span>字节序</span>
          <select :value="String(field.byte_order || 'big')" @change="updateField(index, { byte_order: ($event.target as HTMLSelectElement).value })">
            <option v-for="option in byteOrderOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </label>
        <label v-if="isNumeric(field.type)" class="pilot-field">
          <span>缩放系数</span>
          <NumericInput :value="field.scale" placeholder="1" @input="setNumber(index, 'scale', $event)" />
        </label>
        <label v-if="field.type === 'checksum' || field.type === 'length'" class="pilot-field">
          <span>从第几字节算起</span>
          <NumericInput integer :value="field.from" placeholder="0" @input="setNumber(index, 'from', $event)" />
        </label>
      </div>
      <small v-if="field.type === 'checksum'" class="frame-row-hint">自动计算它上方已生成的字节（从“第几字节算起”到它前一个字段），填入 1~2 个校验字节。</small>
      <small v-else-if="field.type === 'length'" class="frame-row-hint">自动填入“从第几字节算起”到它前一个字段为止的字节数（1 字节，最多 255）。</small>
    </div>

    <div class="frame-samples">
      <label v-for="name in variableNames" :key="name" class="pilot-field">
        <span>{{ sampleLabel(name) }}</span>
        <input v-model="samples[name]" inputmode="decimal">
      </label>
    </div>
    <div class="frame-preview" :class="{ error: preview?.error }">
      <span>转换结果</span>
      <template v-if="preview?.error">{{ preview.error }}</template>
      <template v-else-if="preview"><code>{{ preview.hex }}</code><small>{{ preview.length }} 字节</small></template>
      <template v-else>计算中…</template>
    </div>
    <small v-if="variableNames.length" class="frame-row-hint">预览按上面的示例值计算；运行时使用变量的实际值。</small>
  </div>
</template>

<style scoped>
.frame-editor { margin-bottom: 10px; }
.frame-section-title { display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px; }
.frame-section-title strong { font-size: 12px; }
.frame-section-title .pilot-secondary-button { margin: 0; }
.frame-empty { margin: 0 0 8px; padding: 8px 10px; border-radius: 6px; color: var(--text-2); background: var(--surface-3); font-size: 10.5px; line-height: 1.6; }
.frame-empty code { font-size: 10px; }
.frame-row { margin-bottom: 8px; padding: 8px; border: 1px solid var(--border); border-radius: 7px; background: var(--surface); }
.frame-row-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 7px; }
.frame-row-head > span { font-size: 11.5px; font-weight: 700; color: var(--text-2); }
.frame-row-head button { width: 23px; height: 23px; margin-left: 3px; padding: 0; border: 1px solid var(--border); border-radius: 4px; background: var(--surface-3); color: var(--text-2); }
.frame-row-head button:disabled { opacity: .3; }
/* 自适应栅格：宽面板里横向排开，窄面板里自动换行 */
.frame-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(108px, 1fr)); gap: 8px; }
.frame-grid .pilot-field { margin-bottom: 0; }
.frame-value { grid-column: span 2; }
.frame-row-hint { display: block; margin-top: 6px; color: var(--text-3); font-size: 10.5px; line-height: 1.5; }
.frame-samples { display: grid; grid-template-columns: repeat(auto-fit, minmax(108px, 1fr)); gap: 8px; }
.frame-samples .pilot-field { margin-bottom: 0; }
.frame-preview { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; margin-top: 8px; padding: 8px 10px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface-3); font-size: 11px; }
.frame-preview > span { flex: none; color: var(--text-3); }
.frame-preview code { font-size: 11.5px; color: var(--primary-strong); overflow-wrap: anywhere; }
.frame-preview small { color: var(--text-3); font-size: 10.5px; }
.frame-preview.error { color: var(--fail); background: var(--fail-soft); border-color: color-mix(in srgb, var(--fail) 40%, transparent); }
</style>
