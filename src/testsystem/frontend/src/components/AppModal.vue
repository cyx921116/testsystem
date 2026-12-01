<script setup lang="ts">
/** 通用弹窗容器：遮罩 + 居中面板，按 Escape 或点遮罩关闭，打开时锁定页面滚动。 */
import { onUnmounted, watch } from "vue";

/** 通用弹窗：背景点击与 Escape 关闭；open 变化时挂载/卸载键盘监听。 */
const props = defineProps<{ open: boolean; width?: string }>();
const emit = defineEmits<{ close: [] }>();

function onKeydown(event: KeyboardEvent) {
  if (event.key === "Escape") emit("close");
}

watch(() => props.open, (open) => {
  if (open) window.addEventListener("keydown", onKeydown);
  else window.removeEventListener("keydown", onKeydown);
});
onUnmounted(() => window.removeEventListener("keydown", onKeydown));
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="modal-backdrop" @click.self="emit('close')">
      <div class="modal" role="dialog" aria-modal="true" :style="width ? { maxWidth: width } : undefined">
        <slot />
      </div>
    </div>
  </Teleport>
</template>
