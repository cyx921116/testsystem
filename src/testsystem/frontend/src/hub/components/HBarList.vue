<script setup lang="ts">
/**
 * 横向排行条：名字 + 数值 + 一条按最大值等比的条（失效项排行、工站利用率、操作员…）。
 * 监听了 select 事件时每行可点（点了把名字交给页面当筛选条件）。
 */
import { computed, useAttrs } from "vue";
import { fmtInt } from "../format";

const props = withDefaults(defineProps<{
  items: { name: string; count: number; sub?: string; tone?: string }[];
  /** 条的基准：不传取各项里的最大值 */
  max?: number | null;
  /** 数值保留的小数位（百分比用 1） */
  digits?: number;
  /** 数值后面的单位（如 “%”） */
  suffix?: string;
}>(), { max: null, digits: 0, suffix: "" });

const emit = defineEmits<{ select: [name: string] }>();
const attrs = useAttrs();
const clickable = computed(() => typeof attrs.onSelect === "function");
const top = computed(() => Math.max(props.max ?? 0, ...props.items.map((item) => Number(item.count) || 0), 0));
const widthOf = (count: number) => (top.value > 0 ? Math.max((Number(count) / top.value) * 100, Number(count) > 0 ? 1.5 : 0) : 0);
const textOf = (count: number) => `${props.digits > 0 ? Number(count || 0).toFixed(props.digits) : fmtInt(count)}${props.suffix}`;
</script>

<template>
  <div class="hbar-list">
    <div
      v-for="item in items" :key="item.name" class="hbar-row" :class="{ clickable }"
      :style="{ '--bar': item.tone || 'var(--c-cyan)' }"
      :title="item.sub || item.name"
      @click="clickable && emit('select', item.name)"
    >
      <span class="hbar-label">{{ item.name || "（未填）" }}</span>
      <span class="hbar-value">{{ textOf(item.count) }}</span>
      <span class="hbar-track"><span class="hbar-fill" :style="{ width: `${widthOf(item.count)}%` }" /></span>
      <span v-if="item.sub" class="hbar-sub">{{ item.sub }}</span>
    </div>
  </div>
</template>
