<script lang="ts">
const modalPanels = new Map<symbol, HTMLElement>();
</script>

<script setup lang="ts">
/**
 * 通用弹窗容器：遮罩 + 面板，按 Escape 或点遮罩关闭。
 *
 * 多个弹窗叠加时（比如报告详情上再开确认框）：
 * - Escape 只关最上面那一个（按打开顺序维护的弹窗栈）；
 * - 焦点移进弹窗并在其中循环，Tab 不会跑到遮罩后面的页面上；关闭后焦点回到打开前的位置。
 *
 * 用法一（推荐）：传 title，默认插槽是正文，#footer 插槽是底部按钮。
 * 用法二（兼容旧弹窗）：不传 title，默认插槽里自己放 card-header / 正文 / 按钮。
 * printable：打印时保留这个弹窗（比如报告详情），其余页面内容与弹窗都不打印。
 * mandatory：必须操作才能继续的弹窗（人工确认/输入）——没有关闭按钮，Escape 与点遮罩都不关，
 * 由页面在流程推进后把它收起；焦点圈定与弹窗栈登记照常（开着时屏蔽 F2 这类页面快捷键）。
 */
import { nextTick, onUnmounted, ref, watch } from "vue";
import { modalStack } from "../stores/modals";

const props = defineProps<{ open: boolean; width?: string; title?: string; eyebrow?: string; closeOnBackdrop?: boolean; printable?: boolean; mandatory?: boolean }>();
const emit = defineEmits<{ close: [] }>();

const panel = ref<HTMLElement | null>(null);
const id = Symbol("modal");
/** 层叠层级：按打开顺序递增。弹窗都是同级的 fixed 层，不这样做的话谁在上面取决于挂载顺序而不是打开顺序。 */
const zIndex = ref(100);
let previousFocus: HTMLElement | null = null;
let opened = false;

function onBackdrop() {
  if (props.closeOnBackdrop !== false && !props.mandatory) emit("close");
}

function onKeydown(event: KeyboardEvent) {
  if (modalStack[modalStack.length - 1] !== id) return; // 不是最上面的弹窗：不处理
  if (event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    if (props.mandatory) return; // 必须操作的弹窗：吞掉 Escape 但不关闭
    emit("close");
    return;
  }
  if (event.key !== "Tab" || !panel.value) return;
  const focusable = Array.from(
    panel.value.querySelectorAll<HTMLElement>(
      'a[href], button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])',
    ),
  ).filter((element) => element.offsetParent !== null);
  if (!focusable.length) {
    event.preventDefault();
    panel.value.focus();
    return;
  }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  const active = document.activeElement;
  const outside = !panel.value.contains(active);
  if (event.shiftKey && (active === first || active === panel.value || outside)) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && (active === last || outside)) {
    event.preventDefault();
    first.focus();
  }
}

async function onOpen() {
  if (opened) return;
  opened = true;
  zIndex.value = 100 + modalStack.length;
  modalStack.push(id);
  previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  window.addEventListener("keydown", onKeydown);
  await nextTick();
  if (!opened || !props.open) return;
  if (panel.value) modalPanels.set(id, panel.value);
  // 焦点落点：标了 autofocus 的控件 > 第一个输入框 > 弹窗面板本身
  const target = panel.value?.querySelector<HTMLElement>("[autofocus], input:not([type=checkbox]), select, textarea")
    ?? panel.value;
  target?.focus();
}

function onClose() {
  const index = modalStack.indexOf(id);
  opened = false;
  modalPanels.delete(id);
  window.removeEventListener("keydown", onKeydown);
  if (index < 0) return;
  const wasTop = index === modalStack.length - 1;
  modalStack.splice(index, 1);
  const restoreTarget = previousFocus;
  previousFocus = null;
  if (!wasTop) return;
  void nextTick(() => {
    if (modalStack.length > 0) {
      const topId = modalStack[modalStack.length - 1];
      const target = modalPanels.get(topId) ?? Array.from(document.querySelectorAll<HTMLElement>('.modal-backdrop [role="dialog"]')).pop();
      target?.focus();
      return;
    }
    if (restoreTarget && document.contains(restoreTarget)) restoreTarget.focus();
  });
}

watch(() => props.open, (open) => { if (open) void onOpen(); else onClose(); }, { immediate: true });
onUnmounted(onClose);
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="modal-backdrop" :class="{ 'print-keep': printable }" :style="{ zIndex }" @click.self="onBackdrop">
      <div
        ref="panel"
        class="modal"
        :class="{ legacy: !title }"
        role="dialog"
        aria-modal="true"
        :aria-label="title || undefined"
        tabindex="-1"
        :style="width ? { maxWidth: width } : undefined"
      >
        <template v-if="title">
          <div class="modal-header">
            <div>
              <span v-if="eyebrow" class="eyebrow">{{ eyebrow }}</span>
              <h3>{{ title }}</h3>
            </div>
            <button v-if="!mandatory" class="modal-close" type="button" aria-label="关闭" @click="emit('close')">×</button>
          </div>
          <div class="modal-body"><slot /></div>
          <div v-if="$slots.footer" class="modal-footer"><slot name="footer" /></div>
        </template>
        <slot v-else />
      </div>
    </div>
  </Teleport>
</template>
