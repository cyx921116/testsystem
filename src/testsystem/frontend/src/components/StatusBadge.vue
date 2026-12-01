<script setup lang="ts">
/** 状态徽标：把后端状态码（PASS/FAIL/RUNNING 等）映射为彩色胶囊 + 中文文案。 */
import { computed } from "vue";

/** 状态徽标：PASS/FAIL/RUNNING/PENDING/SUCCESS 等着色由 main.css 的 badge-* 决定。 */
const props = defineProps<{ status?: string }>();
const value = computed(() => props.status || "PENDING");
</script>

<template>
  <span class="badge" :class="`badge-${value.toLowerCase()}`">{{ value }}</span>
</template>
