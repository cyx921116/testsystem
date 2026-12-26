<script setup lang="ts">
/** 时间线连接线 + 插入点：点 ＋ 展开节点类型调色板；也是拖拽落点。 */
import { computed, inject } from "vue";
import TimelinePalette from "./TimelinePalette.vue";
import ClipboardPasteButton from "./ClipboardPasteButton.vue";
import { pathKey } from "./model";
import type { Path } from "./types";
import { timelineCtlKey } from "./timelineCtl";

const props = defineProps<{ sequencePath: Path; index: number }>();
const ctl = inject(timelineCtlKey)!;

const paletteId = computed(() => `${pathKey(props.sequencePath)}@${props.index}`);
const open = computed(() => ctl.paletteKey === paletteId.value);
</script>

<template>
  <div
    class="flw-link"
    :class="{ open }"
    @dragover.prevent
    @drop.prevent="ctl.dropAt(sequencePath, index)"
  >
    <button
      type="button"
      class="flw-add"
      :class="{ open }"
      title="在此插入节点"
      aria-label="在此插入节点"
      @click.stop="ctl.togglePalette(paletteId)"
    >＋</button>
    <ClipboardPasteButton kind="node" compact label="粘贴节点" class="flw-insert-paste-node" @paste="ctl.pasteNode(sequencePath, index)" />
  </div>
  <TimelinePalette :sequence-path="sequencePath" :index="index" />
</template>

<style scoped>
.flw-link { position: relative; width: 2px; height: 26px; margin: 0 auto; background: var(--border-strong); }
.flw-add {
  position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%);
  width: 18px; height: 18px; padding: 0; border-radius: 50%;
  border: 1px solid var(--border-strong); background: var(--surface-3);
  color: var(--text-3); font-size: 12px; line-height: 1;
  display: flex; align-items: center; justify-content: center;
  transition: border-color .12s, color .12s, background .12s;
}
.flw-add:hover, .flw-add.open { border-color: var(--primary-border); color: var(--primary); background: var(--primary-soft); }
.flw-link > .flw-insert-paste-node { position: absolute; left: calc(50% + 15px); top: 50%; transform: translateY(-50%); z-index: 4; box-shadow: var(--shadow); }
</style>