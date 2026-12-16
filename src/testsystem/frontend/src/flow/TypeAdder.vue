<script setup lang="ts">
/**
 * 类型选择浮层：点触发器弹出一次点击即可添加的菜单（替代原生 select + 按钮两步操作）。
 * 菜单 Teleport 到 body、fixed 定位，因此在大纲滚动区 / Inspector 滚动区里也不会被裁切；
 * 靠近视口底部时自动向上展开。同一时刻只开一个菜单（见 typeMenu.ts）。
 */
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { nextTypeMenuId, openTypeMenu } from "./typeMenu";

const props = defineProps<{ options: Record<string, string>; label: string; compact?: boolean; title?: string }>();
const emit = defineEmits<{ add: [type: string] }>();

const id = nextTypeMenuId();
const open = computed(() => openTypeMenu.value === id);
const trigger = ref<HTMLButtonElement | null>(null);
const menu = ref<HTMLElement | null>(null);
const position = ref({ top: 0, left: 0 });

/** 菜单尺寸估算：按条目数与最大高度取一个保守值，用于判断是否需要向上翻转。 */
const MENU_WIDTH = 236;
const MENU_MAX_HEIGHT = 340;

function close() {
  if (open.value) openTypeMenu.value = null;
}

function toggle() {
  if (open.value) {
    close();
    return;
  }
  const rect = trigger.value?.getBoundingClientRect();
  if (!rect) return;
  const height = Math.min(MENU_MAX_HEIGHT, Object.keys(props.options).length * 30 + 10);
  const width = Math.min(MENU_WIDTH, Math.max(160, window.innerWidth - 16));
  const left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8));
  const below = rect.bottom + 6;
  const top = below + height > window.innerHeight - 8 ? Math.max(8, rect.top - height - 6) : below;
  position.value = { left, top };
  openTypeMenu.value = id;
}

function choose(type: string) {
  emit("add", type);
  close();
}

/** 浮层打开期间才挂全局监听：页面上可能同时存在几百个 TypeAdder，不能每个都常驻监听。 */
function onDocumentClick(event: MouseEvent) {
  const target = event.target as Node | null;
  if (target && (trigger.value?.contains(target) || menu.value?.contains(target))) return;
  close();
}

function onKeydown(event: KeyboardEvent) {
  if (event.key === "Escape") close();
}

/** 菜单内滚动（max-height 列表）是用户想要的交互：不关闭；菜单外的滚轮/触摸才关闭浮层。 */
function onGesture(event: Event) {
  if (menu.value?.contains(event.target as Node)) return;
  close();
}

function bindGlobal() {
  // capture 阶段：点到的按钮如果自己 stopPropagation（行内操作按钮很多这样写），也能关掉菜单
  document.addEventListener("click", onDocumentClick, true);
  document.addEventListener("keydown", onKeydown);
  window.addEventListener("resize", close);
  // 用 wheel / touchmove 而不是 scroll：Playwright 等自动化点击前的 scrollIntoView 也会触发 scroll，
  // 会把刚打开的菜单立刻关掉；wheel 事件会从菜单冒泡到 window——过滤掉菜单内的，否则滚轮一滚菜单就消失
  window.addEventListener("wheel", onGesture, { passive: true });
  window.addEventListener("touchmove", onGesture, { passive: true });
}

function unbindGlobal() {
  document.removeEventListener("click", onDocumentClick, true);
  document.removeEventListener("keydown", onKeydown);
  window.removeEventListener("resize", close);
  window.removeEventListener("wheel", onGesture);
  window.removeEventListener("touchmove", onGesture);
}

watch(open, (value) => {
  if (value) bindGlobal();
  else unbindGlobal();
});

onBeforeUnmount(() => {
  unbindGlobal();
  if (open.value) openTypeMenu.value = null;
});
</script>

<template>
  <span class="type-adder">
    <button
      ref="trigger"
      type="button"
      class="type-adder-trigger"
      :class="{ compact: compact, open: open }"
      :title="title || label"
      @click="toggle"
    >{{ label }}<span v-if="!compact" class="type-adder-caret">▾</span></button>
  </span>
  <Teleport to="body">
    <div
      v-if="open"
      ref="menu"
      class="type-adder-menu"
      :style="{ top: `${position.top}px`, left: `${position.left}px` }"
      @click.stop
    >
      <button
        v-for="(text, key) in options"
        :key="key"
        type="button"
        class="type-adder-item"
        @click="choose(key)"
      >{{ text }}</button>
    </div>
  </Teleport>
</template>

<style>
/* 非 scoped：菜单被 Teleport 到 body；触发器也会用在大纲等不同组件里，样式需要全局可见。 */
.type-adder { display: inline-flex; flex: none; }
.type-adder-trigger {
  padding: 6px 10px;
  border: 1px solid var(--border-strong);
  border-radius: 6px;
  color: var(--primary-strong);
  background: var(--surface-2);
  font-size: 11.5px;
  white-space: nowrap;
}
.type-adder-trigger:hover, .type-adder-trigger.open { border-color: var(--primary); background: var(--primary-soft); }
.type-adder-trigger.compact {
  padding: 0 4px;
  border-color: transparent;
  background: transparent;
  color: var(--text-3);
  font-size: 10px;
  line-height: 14px;
}
.type-adder-trigger.compact:hover, .type-adder-trigger.compact.open {
  border-color: var(--border);
  background: var(--surface-3);
  color: var(--primary-strong);
}
.type-adder-caret { margin-left: 4px; opacity: .6; font-size: 9px; }
.type-adder-menu {
  position: fixed;
  z-index: 80;
  width: min(236px, calc(100vw - 16px));
  max-height: 340px;
  overflow-y: auto;
  padding: 4px;
  border: 1px solid var(--border-strong);
  border-radius: 9px;
  background: var(--surface);
  box-shadow: var(--shadow-lg);
}
.type-adder-item {
  display: block;
  width: 100%;
  padding: 7px 9px;
  border-radius: 6px;
  color: var(--text);
  text-align: left;
  font-size: 12px;
}
.type-adder-item:hover { background: var(--surface-2); color: var(--primary-strong); }
</style>
