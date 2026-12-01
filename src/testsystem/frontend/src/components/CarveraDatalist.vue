<script setup lang="ts">
/** Carvera 文件下拉：全局唯一的 datalist 宿主，为各文件路径输入框提供工作站文件候选。 */
import { carveraFiles } from "../stores/carveraFiles";
</script>

<template>
  <!-- Carvera 设备文件共享下拉：文件参数输入框聚焦时由 loadCarveraFileOptions 填充 -->
  <datalist id="carvera-file-options">
    <option v-for="entry in carveraFiles.entries" :key="entry.path" :value="entry.path">
      {{ entry.directory ? "目录（选中后再次聚焦可进入）" : `${entry.size} B` }}
    </option>
  </datalist>
</template>
