<script setup lang="ts">
/**
 * 控制台图标：按名字取 path，描边跟随文字颜色。
 * 自带 16×16 的默认尺寸：按钮、导航这些地方的 CSS 规则会把它改大改小；
 * 没有规则的地方（提示条、标题旁）也不会因为没有尺寸而铺满容器。
 */
import { ICONS } from "./icons";

defineProps<{ name: string }>();
</script>

<template>
  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path :d="ICONS[name] || ICONS.info" />
  </svg>
</template>
