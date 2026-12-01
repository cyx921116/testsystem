<script setup lang="ts">
/** Toast 宿主：渲染 stores/toast 中的通知队列，逐条带入场动画。 */
import { toasts } from "../stores/toast";
</script>

<template>
  <div class="toast-container" aria-live="polite">
    <div v-for="item in toasts" :key="item.id" class="toast" :class="item.type">{{ item.message }}</div>
  </div>
</template>
