<script setup lang="ts">
/**
 * 十进制转换设置：数值类型 / 字节序 / 缩放（响应方向另有起始偏移、解析字节数）。
 * 键名与通讯配置页的“下发编码 / 响应解析”字段一致，保存在动作的 codec 里，运行时覆盖通讯项配置。
 */
import { byteOrderOptions, valueTypeOptions } from "../lib/constants";

const props = defineProps<{ direction: "send" | "receive"; modelValue: Record<string, any> }>();
const emit = defineEmits<{ "update:modelValue": [codec: Record<string, any>] }>();

function value(key: string, fallback: unknown): unknown {
  return props.modelValue[`${props.direction}_${key}`] ?? fallback;
}

function set(key: string, event: Event) {
  const source = event.target as HTMLInputElement | HTMLSelectElement;
  emit("update:modelValue", { ...props.modelValue, [`${props.direction}_${key}`]: source.value });
}

function setNumber(key: string, event: Event) {
  const text = (event.target as HTMLInputElement).value;
  emit("update:modelValue", { ...props.modelValue, [`${props.direction}_${key}`]: text === "" ? "" : Number(text) });
}
</script>

<template>
  <div class="codec-grid">
    <label class="pilot-field">
      <span>数值类型</span>
      <select :value="String(value('type', 'uint16'))" @change="set('type', $event)">
        <option v-for="option in valueTypeOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
      </select>
    </label>
    <label class="pilot-field">
      <span>字节序</span>
      <select :value="String(value('byte_order', 'big'))" @change="set('byte_order', $event)">
        <option v-for="option in byteOrderOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
      </select>
    </label>
    <template v-if="direction === 'send'">
      <label class="pilot-field">
        <span>缩放系数</span>
        <input type="number" step="any" :value="String(value('scale', 1))" @input="setNumber('scale', $event)">
      </label>
      <small class="codec-note">实际写入设备的值 = 填写的十进制数 × 缩放系数（如 12.3 × 10 = 123，再按数值类型打包）。</small>
    </template>
    <template v-else>
      <label class="pilot-field">
        <span>起始字节偏移</span>
        <input type="number" min="0" step="1" :value="String(value('offset', 0))" @input="setNumber('offset', $event)">
      </label>
      <label class="pilot-field">
        <span>解析字节数</span>
        <input type="number" min="0" step="1" :value="String(value('length', 0))" @input="setNumber('length', $event)">
      </label>
      <label class="pilot-field">
        <span>缩放系数</span>
        <input type="number" step="any" :value="String(value('scale', 1))" @input="setNumber('scale', $event)">
      </label>
      <small class="codec-note">得到的数值 = 解析值 × 缩放系数（如原始值 1200 × 0.01 = 12.0）；字节数填 0 表示从偏移处解析到结尾。</small>
    </template>
  </div>
</template>

<style scoped>
/* 自适应栅格：步骤列表里横向排开，画布属性面板里自动换行 */
.codec-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(118px, 1fr)); gap: 8px; margin-bottom: 10px; }
.codec-grid .pilot-field { margin-bottom: 0; }
.codec-note { grid-column: 1 / -1; color: var(--text-3); font-size: 10.5px; line-height: 1.5; }
</style>
