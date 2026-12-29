<script setup lang="ts">
/**
 * “按字段拆分”的响应解析规则：可选帧头（不符直接判失败）、可选校验（不符判失败）、字段表（名字 + 类型 + 位置 + 字节序 + 缩放）。
 * 位置留空表示紧接上一个字段。拆分结果是一个对象：断言里写 ${变量.字段名}，另有 ${变量.raw_hex}。
 */
import { computed } from "vue";
import NumericInput from "../components/NumericInput.vue";
import { byteOrderOptions, checksumOptions, valueTypeOptions } from "../lib/constants";
import type { ParseSpec } from "../lib/types";

type ParseField = ParseSpec["fields"][number];
type Checksum = NonNullable<ParseSpec["checksum"]>;

const props = defineProps<{ modelValue: ParseSpec }>();
const emit = defineEmits<{ "update:modelValue": [spec: ParseSpec] }>();

const spec = computed<ParseSpec>(() => props.modelValue || { fields: [] });
const fields = computed<ParseField[]>(() => spec.value.fields || []);
const checksum = computed<Checksum | null>(() => spec.value.checksum || null);
const hasChecksum = computed(() => !!checksum.value);
/** 校验位置：帧尾（-1）或指定的字节位置。 */
const positionMode = computed(() => ((checksum.value?.offset ?? -1) === -1 ? "-1" : "custom"));
/** 提示文案里的写法示例。 */
const usageExample = "${变量名.字段名}";

function patch(value: Partial<ParseSpec>) {
  const next: ParseSpec = { ...spec.value, ...value };
  if (!next.checksum) delete next.checksum;  // “不校验”时不留下空对象
  emit("update:modelValue", next);
}

function toggleChecksum(event: Event) {
  const algorithm = (event.target as HTMLSelectElement).value;
  patch({ checksum: algorithm ? { algorithm, from: 0, offset: -1, byte_order: "big" } : null });
}

function changePositionMode(event: Event) {
  const mode = (event.target as HTMLSelectElement).value;
  patchChecksum({ offset: mode === "-1" ? -1 : Math.max(0, checksum.value?.offset ?? 0) });
}

function patchChecksum(value: Partial<Checksum>) {
  const next: Checksum = { ...(checksum.value || { algorithm: "sum8", from: 0, offset: -1, byte_order: "big" }), ...value };
  if (next.offset === undefined) delete next.offset;
  if (next.from === undefined) delete next.from;
  patch({ checksum: next });
}

function updateField(index: number, value: Partial<ParseField>) {
  patch({ fields: fields.value.map((field, i) => (i === index ? { ...field, ...value } : field)) });
}

function addField() {
  patch({ fields: [...fields.value, { name: `field_${fields.value.length + 1}`, type: "uint8", byte_order: "big", scale: 1 }] });
}

function moveField(index: number, direction: -1 | 1) {
  const next = [...fields.value];
  [next[index + direction], next[index]] = [next[index], next[index + direction]];
  patch({ fields: next });
}

function removeField(index: number) {
  patch({ fields: fields.value.filter((_, i) => i !== index) });
}
</script>

<template>
  <div class="parse-editor">
    <div class="parse-grid">
      <label class="pilot-field">
        <span>帧头（HEX，可留空）</span>
        <input :value="String(spec.header ?? '')" placeholder="如 AA 55" @input="patch({ header: ($event.target as HTMLInputElement).value })">
      </label>
      <label class="pilot-field">
        <span>校验（可留空）</span>
        <select :value="checksum?.algorithm || ''" @change="toggleChecksum">
          <option value="">不校验</option>
          <option v-for="option in checksumOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
        </select>
      </label>
      <template v-if="hasChecksum">
        <label class="pilot-field">
          <span>校验位置</span>
          <select :value="positionMode" @change="changePositionMode">
            <option value="-1">帧尾（最后 1~2 字节）</option>
            <option value="custom">指定字节位置…</option>
          </select>
        </label>
        <label v-if="(checksum?.offset ?? -1) !== -1" class="pilot-field">
          <span>字节位置（从 0 起）</span>
          <NumericInput integer :value="checksum?.offset" placeholder="-1" @input="patchChecksum({ offset: $event === '' ? undefined : $event })" />
        </label>
        <label class="pilot-field">
          <span>校验从第几字节算起</span>
          <NumericInput integer :value="checksum?.from" placeholder="0" @input="patchChecksum({ from: $event === '' ? undefined : $event })" />
        </label>
        <label v-if="checksum?.algorithm.startsWith('crc16')" class="pilot-field">
          <span>校验字节序</span>
          <select :value="String(checksum?.byte_order || 'big')" @change="patchChecksum({ byte_order: ($event.target as HTMLSelectElement).value })">
            <option v-for="option in byteOrderOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </label>
      </template>
    </div>

    <div class="parse-section-title">
      <strong>字段表（从帧头之后依次取，或按指定位置取）</strong>
      <button type="button" class="pilot-secondary-button" @click="addField">+ 添加字段</button>
    </div>
    <div v-for="(field, index) in fields" :key="index" class="parse-row">
      <div class="parse-row-head">
        <span>字段 {{ index + 1 }}</span>
        <div>
          <button type="button" title="上移" :disabled="index === 0" @click="moveField(index, -1)">↑</button>
          <button type="button" title="下移" :disabled="index === fields.length - 1" @click="moveField(index, 1)">↓</button>
          <button type="button" title="删除字段" @click="removeField(index)">×</button>
        </div>
      </div>
      <div class="parse-grid">
        <label class="pilot-field">
          <span>字段名（变量里的一级）</span>
          <input :value="String(field.name ?? '')" maxlength="40" placeholder="如 voltage" @input="updateField(index, { name: ($event.target as HTMLInputElement).value })">
        </label>
        <label class="pilot-field">
          <span>类型</span>
          <select :value="String(field.type || 'uint8')" @change="updateField(index, { type: ($event.target as HTMLSelectElement).value })">
            <option v-for="option in valueTypeOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </label>
        <label class="pilot-field">
          <span>字节位置（留空=紧接上一个）</span>
          <NumericInput integer :value="field.offset" placeholder="自动" @input="updateField(index, { offset: $event === '' ? undefined : $event })" />
        </label>
        <label class="pilot-field">
          <span>字节序</span>
          <select :value="String(field.byte_order || 'big')" @change="updateField(index, { byte_order: ($event.target as HTMLSelectElement).value })">
            <option v-for="option in byteOrderOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </label>
        <label class="pilot-field">
          <span>缩放系数</span>
          <NumericInput :value="field.scale" placeholder="1" @input="updateField(index, { scale: $event === '' ? undefined : $event })" />
        </label>
      </div>
    </div>
    <small class="parse-hint">拆分结果保存为对象：断言的“实际值”填 <code>{{ usageExample }}</code> 这样的字段路径（示例：<code>${{ "{resp.voltage}" }}</code>）；原始数据的十六进制在 <code>${{ "{resp.raw_hex}" }}</code>。帧头或校验不符时测试项直接失败，并提示期望值与实际值。</small>
  </div>
</template>

<style scoped>
.parse-editor { margin-bottom: 10px; }
/* 自适应栅格：宽面板里横向排开，窄面板里自动换行 */
.parse-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(118px, 1fr)); gap: 8px; }
.parse-grid .pilot-field { margin-bottom: 0; }
.parse-section-title { display: flex; align-items: center; justify-content: space-between; margin: 10px 0 8px; }
.parse-section-title strong { font-size: 12px; }
.parse-section-title .pilot-secondary-button { margin: 0; }
.parse-row { margin-bottom: 8px; padding: 8px; border: 1px solid var(--border); border-radius: 7px; background: var(--surface); }
.parse-row-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 7px; }
.parse-row-head > span { font-size: 11.5px; font-weight: 700; color: var(--text-2); }
.parse-row-head button { width: 23px; height: 23px; margin-left: 3px; padding: 0; border: 1px solid var(--border); border-radius: 4px; background: var(--surface-3); color: var(--text-2); }
.parse-row-head button:disabled { opacity: .3; }
.parse-hint { display: block; color: var(--text-3); font-size: 10.5px; line-height: 1.6; }
.parse-hint code { font-size: 10px; }
</style>
