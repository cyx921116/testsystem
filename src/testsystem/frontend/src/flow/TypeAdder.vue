<script setup lang="ts">
/** 类型选择弹层：添加节点或动作时的分类选择器（测试项/条件/并行/循环等）。 */
import { ref } from "vue";

/** 类型选择 + 添加按钮（动作追加器 / 嵌套节点追加器共用）。 */
const props = defineProps<{ options: Record<string, string>; label: string }>();
const emit = defineEmits<{ add: [type: string] }>();
const type = ref(Object.keys(props.options)[0]);
</script>

<template>
  <span class="pilot-nested-adder">
    <select v-model="type">
      <option v-for="(text, key) in options" :key="key" :value="key">{{ text }}</option>
    </select>
    <button type="button" class="pilot-secondary-button" @click="emit('add', type)">{{ label }}</button>
  </span>
</template>
