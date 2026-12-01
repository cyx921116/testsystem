<script setup lang="ts">
/** 小数列表输入：逗号分隔输入多个数值（如电压上下限），实时解析为数字数组。 */
import { ref, watch } from "vue";

/** 十进制列表输入（J-Link 写内存字节等）：逗号/空白分隔，全部合法才回写。 */
const props = defineProps<{ value: unknown }>();
const emit = defineEmits<{ change: [value: number[]] }>();

const serialized = () => (Array.isArray(props.value) ? props.value.join(", ") : "");
const text = ref(serialized());
const valid = ref(true);

watch(serialized, (next) => { text.value = next; });

function onInput(event: Event) {
  const next = (event.target as HTMLInputElement).value;
  text.value = next;
  const parts = next.split(/[,，\s]+/).filter(Boolean);
  const isValid = parts.length > 0 && parts.every((part) => /^-?(?:\d+(?:\.\d*)?|\.\d+)$/.test(part));
  valid.value = isValid;
  if (isValid) emit("change", parts.map(Number));
}
</script>

<template>
  <input :class="{ invalid: !valid }" inputmode="decimal" placeholder="例如：0, 255, 16" :value="text" @input="onInput">
</template>
