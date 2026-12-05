<script setup lang="ts">
/**
 * 趋势图：手写 SVG 折线图（项目没有图表库）。多条曲线共用纵轴，横轴为轮次先后；
 * 点很多时只画折线不画圆点；鼠标悬停显示对齐到最近一轮的参考线和各曲线的值。
 */
import { computed, onMounted, onUnmounted, ref } from "vue";
import type { TrendSeries } from "../lib/types";

const props = defineProps<{
  /** 各曲线的数值，按轮次先后排列；不同曲线长度可以不同（横轴取最长的一条） */
  series: TrendSeries[];
  /** 每个点对应的时间文本（与最长曲线的下标对齐） */
  labels?: string[];
  height?: number;
}>();

const PAD = { left: 58, right: 14, top: 12, bottom: 24 };
const container = ref<HTMLElement | null>(null);
const width = ref(760);
const hoverIndex = ref<number | null>(null);
let observer: ResizeObserver | null = null;

onMounted(() => {
  // 画布宽度跟随容器：viewBox 的宽等于实际像素宽，文字和线宽才不会被拉伸
  observer = new ResizeObserver((entries) => {
    width.value = Math.max(320, Math.floor(entries[0].contentRect.width));
  });
  if (container.value) observer.observe(container.value);
});
onUnmounted(() => observer?.disconnect());

const height = computed(() => props.height ?? 220);
const innerWidth = computed(() => width.value - PAD.left - PAD.right);
const innerHeight = computed(() => height.value - PAD.top - PAD.bottom);
const count = computed(() => Math.max(0, ...props.series.map((item) => item.points.length)));

/** 纵轴范围：全部曲线的最小/最大值，上下各留 8%；没有波动时给出一个可见的区间。 */
const domain = computed(() => {
  const values = props.series.flatMap((item) => item.points).filter((value) => Number.isFinite(value));
  if (!values.length) return { min: 0, max: 1 };
  let min = Math.min(...values);
  let max = Math.max(...values);
  if (min === max) {
    const pad = Math.abs(min) * 0.1 || 1;
    min -= pad;
    max += pad;
  } else {
    const pad = (max - min) * 0.08;
    min -= pad;
    max += pad;
  }
  return { min, max };
});

function x(index: number): number {
  return PAD.left + (count.value > 1 ? (index / (count.value - 1)) * innerWidth.value : innerWidth.value / 2);
}

function y(value: number): number {
  const { min, max } = domain.value;
  return PAD.top + (1 - (value - min) / (max - min)) * innerHeight.value;
}

/** 各曲线的折线坐标串；取不到数值的点处断开。 */
const lines = computed(() =>
  props.series.map((item) => {
    const segments: string[] = [];
    let current: string[] = [];
    item.points.forEach((value, index) => {
      if (Number.isFinite(value)) {
        current.push(`${x(index).toFixed(1)},${y(value).toFixed(1)}`);
      } else if (current.length) {
        segments.push(current.join(" "));
        current = [];
      }
    });
    if (current.length) segments.push(current.join(" "));
    return { name: item.name, color: item.color, segments, points: item.points };
  }),
);

/** 四条横向网格线及对应的纵轴刻度值。 */
const gridLines = computed(() => {
  const { min, max } = domain.value;
  return [0, 1, 2, 3, 4].map((step) => {
    const value = min + ((max - min) * step) / 4;
    return { value, y: y(value) };
  });
});

/** 悬停位置上有值的曲线：画圆点并在提示框里列出数值。 */
const hovered = computed(() => {
  const index = hoverIndex.value;
  if (index === null) return [];
  return lines.value
    .map((line) => ({ name: line.name, color: line.color, value: line.points[index] }))
    .filter((item) => Number.isFinite(item.value));
});

function formatNumber(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  return String(Number(value.toPrecision(5)));
}

function onMove(event: MouseEvent) {
  if (!count.value) return;
  const rect = (event.currentTarget as SVGElement).getBoundingClientRect();
  const position = event.clientX - rect.left;
  const ratio = Math.min(1, Math.max(0, (position - PAD.left) / innerWidth.value));
  hoverIndex.value = count.value > 1 ? Math.round(ratio * (count.value - 1)) : 0;
}

function hoverTitle(): string {
  const index = hoverIndex.value ?? 0;
  const label = props.labels?.[index];
  return label ? `记录 ${index + 1} · ${label}` : `记录 ${index + 1}`;
}
</script>

<template>
  <div ref="container" class="trend-chart" :style="{ height: `${height}px` }">
    <svg
      v-if="count"
      :viewBox="`0 0 ${width} ${height}`"
      @mousemove="onMove"
      @mouseleave="hoverIndex = null"
    >
      <g v-for="line in gridLines" :key="line.y">
        <line :x1="PAD.left" :x2="width - PAD.right" :y1="line.y" :y2="line.y" class="grid" />
        <text :x="PAD.left - 8" :y="line.y + 3.5" class="tick" text-anchor="end">{{ formatNumber(line.value) }}</text>
      </g>
      <template v-for="line in lines" :key="line.name">
        <polyline v-for="(segment, index) in line.segments" :key="index" :points="segment" class="line" :stroke="line.color" />
      </template>
      <line v-if="hoverIndex !== null" :x1="x(hoverIndex)" :x2="x(hoverIndex)" :y1="PAD.top" :y2="height - PAD.bottom" class="guide" />
      <circle
        v-for="item in hovered"
        :key="item.name"
        :cx="x(hoverIndex ?? 0)"
        :cy="y(item.value)"
        r="3.2"
        :fill="item.color"
      />
      <text v-if="labels?.length" :x="PAD.left" :y="height - 6" class="tick">{{ labels[0] }}</text>
      <text v-if="labels?.length" :x="width - PAD.right" :y="height - 6" class="tick" text-anchor="end">{{ labels[labels.length - 1] }}</text>
    </svg>
    <p v-else class="trend-empty">还没有可画的曲线：通道跑完第一轮后，这里显示监控变量随轮次的变化。</p>
    <div
      v-if="hoverIndex !== null && hovered.length"
      class="trend-tooltip"
      :style="{ left: `${Math.min(84, Math.max(4, (x(hoverIndex) / width) * 100))}%` }"
    >
      <strong>{{ hoverTitle() }}</strong>
      <span v-for="item in hovered" :key="item.name"><i :style="{ background: item.color }" />{{ item.name }}：{{ formatNumber(item.value) }}</span>
    </div>
  </div>
</template>

<style scoped>
.trend-chart { position: relative; width: 100%; }
.trend-chart svg { display: block; width: 100%; height: 100%; overflow: visible; }
.grid { stroke: var(--border); stroke-width: 1; stroke-dasharray: 3 5; }
.tick { fill: var(--text-3); font-size: 10px; font-family: var(--mono); }
.line { fill: none; stroke-width: 1.6; stroke-linejoin: round; stroke-linecap: round; }
.guide { stroke: var(--text-3); stroke-width: 1; stroke-dasharray: 2 3; }
.trend-empty {
  margin: 0; display: grid; place-items: center; height: 100%; min-height: 120px;
  border: 1px dashed var(--border); border-radius: var(--radius);
  color: var(--text-3); font-size: 12px; padding: 12px; text-align: center;
}
.trend-tooltip {
  position: absolute; top: 4px; transform: translateX(-50%);
  display: grid; gap: 2px; padding: 7px 10px;
  border: 1px solid var(--border-strong); border-radius: 6px;
  background: rgba(10, 11, 14, .94); box-shadow: var(--shadow-lg);
  font-size: 11px; white-space: nowrap; pointer-events: none; z-index: 2;
}
.trend-tooltip strong { color: var(--text); font-weight: 600; font-family: var(--mono); font-size: 10.5px; }
.trend-tooltip span { display: flex; align-items: center; gap: 6px; color: var(--text-2); font-family: var(--mono); }
.trend-tooltip i { width: 10px; height: 2px; border-radius: 1px; }
</style>
