<script setup lang="ts">
/** 跨脚本剪贴板粘贴按钮：kind="action" 粘贴单个动作，kind="node" 粘贴整个步骤/节点；clipboard 类型不符时自动隐藏/禁用。 */
import { computed } from "vue";
import { toast } from "../stores/toast";
import { actionTitle } from "./actionText";
import { flowClipboard } from "./clipboard";

const props = defineProps<{ kind: "action" | "node"; compact?: boolean; targetProtocol?: string; label?: string }>();
const emit = defineEmits<{ paste: [] }>();

const PROTOCOL_BOUND_TYPES = new Set(["request", "send", "receive", "execute", "read_signals"]);
const ready = computed(() => flowClipboard.value?.kind === props.kind);

const title = computed(() => {
  const item = flowClipboard.value;
  if (item && item.kind !== props.kind) {
    return props.kind === "node"
      ? "当前剪贴板里是单个动作：如需粘贴整个步骤/节点，请先复制一个完整步骤/节点"
      : "当前剪贴板里是整个步骤/节点：如需粘贴单个动作，请先复制一个动作";
  }
  if (!item) {
    return props.kind === "node"
      ? "剪贴板为空：先在某个步骤/节点行点「复制整个步骤/节点到其他脚本」"
      : "动作剪贴板为空：先在某个动作行点「复制到其他脚本」";
  }
  if (props.kind === "node") {
    return `插入整个步骤/节点「${item.nodeName}」（含配置、动作与分支，来自「${item.scriptName}」）`;
  }
  return `插入剪贴板动作「${item.action ? actionTitle(item.action) : ""}」（来自「${item.scriptName} / ${item.nodeName}」）`;
});

const defaultLabel = computed(() => {
  if (props.label) return props.label;
  return props.kind === "node" ? "粘贴步骤/节点" : "粘贴动作";
});

function onClick(event: MouseEvent) {
  event.stopPropagation();
  event.preventDefault();
  const item = flowClipboard.value;
  if (!item || item.kind !== props.kind) return;
  emit("paste");
  if (props.kind === "action" && item.action && PROTOCOL_BOUND_TYPES.has(item.action.type)
    && props.targetProtocol && item.protocol && props.targetProtocol !== item.protocol) {
    toast(
      `已粘贴动作「${actionTitle(item.action)}」：源协议 ${item.protocol} 与当前协议 ${props.targetProtocol} 不同，请检查动作参数与通讯项`,
    );
  }
}
</script>

<template>
  <button
    v-if="compact"
    v-show="ready"
    type="button"
    class="flow-clip-paste compact"
    :title="title"
    @click="onClick"
    @mousedown.stop
  >{{ label || "粘贴" }}</button>
  <button
    v-else
    type="button"
    class="flow-clip-paste"
    :disabled="!ready"
    :title="title"
    @click="onClick"
  >{{ defaultLabel }}</button>
</template>

<style>
.flow-clip-paste.compact {
  padding: 0 5px;
  border: 1px solid var(--border);
  border-radius: 4px;
  background: var(--surface-2);
  color: var(--primary-strong);
  font-size: 10px;
  line-height: 14px;
  white-space: nowrap;
  cursor: pointer;
}
.flow-clip-paste.compact:hover {
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary-strong);
}
.flow-clip-paste:not(.compact) {
  flex: none;
  padding: 4px 10px;
  border: 1px solid var(--border-strong);
  border-radius: 6px;
  background: var(--surface-2);
  color: var(--primary-strong);
  font-size: 11px;
  white-space: nowrap;
  cursor: pointer;
}
.flow-clip-paste:not(.compact):hover:not(:disabled) {
  border-color: var(--primary);
  background: var(--primary-soft);
}
.flow-clip-paste:not(.compact):disabled {
  opacity: .4;
  cursor: default;
}
</style>
