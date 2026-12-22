<script setup lang="ts">
/** 节点类型调色板：在指定序列位置插入节点（连接线 ＋ 与泳道「插入」共用）。 */
import { computed, inject } from "vue";
import { pathKey } from "./model";
import type { NodeType, Path } from "./types";
import { nodeLabels } from "./types";
import { timelineCtlKey, typeRails } from "./timelineCtl";

const props = defineProps<{ sequencePath: Path; index: number }>();
const ctl = inject(timelineCtlKey)!;

const paletteId = computed(() => `${pathKey(props.sequencePath)}@${props.index}`);
const open = computed(() => ctl.paletteKey === paletteId.value);
</script>

<template>
  <div v-if="open" class="flw-pal" @click.stop>
    <button
      v-for="(label, type) in nodeLabels"
      :key="type"
      type="button"
      class="flw-pal-item"
      @click="ctl.pick(type as NodeType, sequencePath, index)"
    >
      <i class="flw-dot" :style="{ background: typeRails[type as NodeType] }" />
      {{ label }}
    </button>
  </div>
</template>

<style scoped>
.flw-pal { display: flex; gap: 6px; flex-wrap: wrap; justify-content: center; padding: 6px 0 8px; }
.flw-pal-item {
  display: flex; align-items: center; gap: 6px; padding: 5px 11px;
  border: 1px solid var(--border-strong); border-radius: 999px;
  background: var(--surface-2); color: var(--text-2); font-size: 11.5px; font-weight: 600;
  transition: border-color .12s, color .12s, background .12s;
}
.flw-pal-item:hover { border-color: var(--primary-border); color: var(--text); background: var(--surface-3); }
.flw-dot { width: 7px; height: 7px; border-radius: 50%; flex: none; }
</style>