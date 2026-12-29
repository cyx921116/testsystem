<script setup lang="ts">
/** 小数列表输入：逗号分隔输入多个数值（如电压上下限），实时解析为数字数组。 */
import { ref, watch } from "vue";
import { isCompleteNumericText } from "../lib/numericInput";

/** 十进制列表输入（J-Link 写内存字节等）：逗号/空白分隔，全部合法才回写。 */
const props = defineProps<{ value: unknown }>();
const emit = defineEmits<{ change: [value: number[]] }>();

const serialized = () => (Array.isArray(props.value) ? props.value.join(", ") : "");
const text = ref(serialized());
const valid = ref(true);
const focused = ref(false);
let lastEmitted: number[] | null = null;

function sameNumbers(a: number[] | null, b: unknown): boolean {
  return !!a && Array.isArray(b) && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
}

watch(() => props.value, (next) => {
  if (sameNumbers(lastEmitted, next)) return;
  text.value = Array.isArray(next) ? next.join(", ") : "";
  valid.value = true;
  lastEmitted = null;
}, { deep: true });

function onInput(event: Event) {
  const next = (event.target as HTMLInputElement).value;
  text.value = next;
  if (!next.trim()) {
    valid.value = true;
    lastEmitted = [];
    emit("change", []);
    return;
  }
  const parts = next.split(/[,，\s]+/).filter(Boolean);
  const isValid = parts.length > 0 && parts.every((part) => isCompleteNumericText(part));
  valid.value = isValid;
  if (isValid) {
    const numbers = parts.map(Number);
    lastEmitted = numbers;
    emit("change", numbers);
  }
}
</script>

<template>
  <input :class="{ invalid: !valid }" inputmode="decimal" placeholder="例如：0, 255, 16" :value="text" @focus="focused = true" @blur="focused = false" @input="onInput">
</template>
