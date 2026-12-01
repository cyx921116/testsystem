<script setup lang="ts">
/** JSON 输入字段：文本域编辑 JSON 值，失焦时解析校验并回显格式化结果。 */
import { ref, watch } from "vue";

/** JSON 编辑框：本地保留文本态，仅在解析成功时回写（非法输入标红不打断输入）。 */
const props = defineProps<{ value: unknown; rows?: number }>();
const emit = defineEmits<{ change: [value: unknown] }>();

const serialized = () => JSON.stringify(props.value ?? {}, null, 2);
const text = ref(serialized());
const valid = ref(true);

watch(serialized, (next) => { text.value = next; });

function onInput(event: Event) {
  const next = (event.target as HTMLTextAreaElement).value;
  text.value = next;
  try {
    const parsed = JSON.parse(next) as unknown;
    valid.value = true;
    emit("change", parsed);
  } catch {
    valid.value = false;
  }
}
</script>

<template>
  <textarea :class="{ invalid: !valid }" :rows="rows || 4" :value="text" @input="onInput" />
</template>
