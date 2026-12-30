<script setup lang="ts">
/** JSON 输入字段：文本域编辑 JSON 值，失焦时解析校验并回显格式化结果。 */
import { ref, watch } from "vue";
import { jsonFieldWatchUpdate, stringifyJsonField } from "../lib/flowChangeState";

/** JSON 编辑框：本地保留文本态，仅在解析成功时回写（非法输入标红不打断输入）。 */
const props = defineProps<{ value: unknown; rows?: number }>();
const emit = defineEmits<{ change: [value: unknown] }>();

const stringify = stringifyJsonField;
const text = ref(stringify(props.value));
const valid = ref(true);
let lastEmittedJson: string | null = null;

watch(() => JSON.stringify(props.value === undefined ? {} : props.value), () => {
  const update = jsonFieldWatchUpdate(props.value, lastEmittedJson);
  lastEmittedJson = update.nextLastEmittedJson;
  if (!update.applyExternal) return;
  text.value = stringify(props.value);
  valid.value = true;
});

function onInput(event: Event) {
  const next = (event.target as HTMLTextAreaElement).value;
  text.value = next;
  try {
    const parsed = JSON.parse(next) as unknown;
    valid.value = true;
    lastEmittedJson = JSON.stringify(parsed);
    emit("change", parsed);
  } catch {
    valid.value = false;
  }
}

function onBlur() {
  try {
    const parsed = JSON.parse(text.value) as unknown;
    valid.value = true;
    text.value = stringify(parsed);
  } catch {
    valid.value = false;
  }
}
</script>

<template>
  <textarea :class="{ invalid: !valid }" :rows="rows || 4" :value="text" @input="onInput" @blur="onBlur" />
</template>
