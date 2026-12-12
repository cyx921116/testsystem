<script setup lang="ts">
/**
 * 趋势图：堆叠柱（次数 / 台数，左轴）+ 折线（比率，右轴 0~100%），手写 SVG。
 * 时间范围、产品、工站切换后数据直接换（不画过渡动画：每几秒刷新一次，动起来反而晃眼）。
 */
import { computed, ref } from "vue";
import { fmtInt, fmtPct } from "../format";
import { niceMax, tickStep, useElementSize } from "../composables/useSize";

export interface BarSeries { key: string; name: string; color: string; values: (number | null)[] }
export interface LineSeries { key: string; name: string; color: string; values: (number | null)[] }

const props = withDefaults(defineProps<{
  labels: string[];
  bars?: BarSeries[];
  lines?: LineSeries[];
  height?: number;
}>(), { bars: () => [], lines: () => [], height: 220 });

const root = ref<HTMLElement | null>(null);
// 实测的宽高不能叫 width / height：会和同名的 height 属性（图表高度）在模板里撞名，
// 以前 --chart-h 取到的是实测值（容器高度又来自它，恒为 0），图永远画不出来
const { width: boxWidth, height: boxHeight } = useElementSize(root);
const active = ref(-1);

const PAD = { top: 14, right: 46, bottom: 26, left: 48 };
const hasLines = computed(() => props.lines.length > 0);
const plotWidth = computed(() => Math.max(10, boxWidth.value - PAD.left - (hasLines.value ? PAD.right : 12)));
const plotHeight = computed(() => Math.max(10, boxHeight.value - PAD.top - PAD.bottom));
const count = computed(() => Math.max(props.labels.length, 1));

const totals = computed(() => props.labels.map((_label, index) =>
  props.bars.reduce((sum, series) => sum + Number(series.values[index] ?? 0), 0)));
const leftMax = computed(() => niceMax(Math.max(1, ...totals.value)));
const step = computed(() => tickStep(leftMax.value));
const leftTicks = computed(() => {
  const ticks: number[] = [];
  for (let value = 0; value <= leftMax.value + step.value * 0.001; value += step.value) ticks.push(value);
  return ticks;
});
const rightTicks = [0, 25, 50, 75, 100];

const band = computed(() => plotWidth.value / count.value);
const barWidth = computed(() => Math.min(Math.max(band.value * 0.6, 3), 36));
const labelEvery = computed(() => Math.max(1, Math.ceil(count.value / Math.max(2, Math.floor(plotWidth.value / 64)))));

const yLeft = (value: number) => PAD.top + plotHeight.value - (value / leftMax.value) * plotHeight.value;
const yRight = (value: number) => PAD.top + plotHeight.value - (value / 100) * plotHeight.value;
const center = (index: number) => PAD.left + band.value * index + band.value / 2;

/** 每根柱子逐段往上摞：返回 [x, y, h]（空段不画） */
function stacks(index: number): { x: number; y: number; h: number; color: string }[] {
  let base = 0;
  const result = [];
  for (const series of props.bars) {
    const value = Number(series.values[index] ?? 0);
    if (value > 0) {
      const y0 = yLeft(base);
      const y1 = yLeft(base + value);
      result.push({ x: center(index) - barWidth.value / 2, y: y1, h: Math.max(y0 - y1, 0.8), color: series.color });
    }
    base += value;
  }
  return result;
}

/** 折线路径：没有数据（null）的点断开，不拿 0 去连 */
function linePath(values: (number | null)[]): string {
  let path = "";
  let open = false;
  values.forEach((value, index) => {
    if (value === null || value === undefined) {
      open = false;
      return;
    }
    path += `${open ? "L" : "M"}${center(index).toFixed(1)} ${yRight(value).toFixed(1)}`;
    open = true;
  });
  return path;
}

/** 折线上的点：没有数据的位置不画（v-if 比 v-for 先求值，不能写在同一个元素上） */
const dots = computed(() => props.lines.flatMap((series) =>
  series.values.flatMap((value, index) =>
    (value === null || value === undefined ? [] : [{ key: series.key, color: series.color, index, value }]))));

const tooltip = computed(() => {
  const index = active.value;
  if (index < 0 || index >= props.labels.length) return null;
  const rows = [
    ...props.bars.map((series) => ({ name: series.name, color: series.color, text: fmtInt(series.values[index] ?? 0) })),
    ...props.lines.map((series) => ({ name: series.name, color: series.color, text: fmtPct(series.values[index]) })),
  ];
  const x = Math.min(Math.max(center(index) + 14, PAD.left), Math.max(PAD.left, boxWidth.value - 170));
  return { label: props.labels[index], rows, style: { left: `${x}px`, top: `${PAD.top}px` } };
});

function onMove(event: MouseEvent) {
  const rect = (event.currentTarget as HTMLElement).getBoundingClientRect();
  const x = event.clientX - rect.left;
  const index = Math.floor((x - PAD.left) / band.value);
  active.value = index >= 0 && index < props.labels.length ? index : -1;
}
</script>

<template>
  <div class="chart">
    <div ref="root" class="chart-box" :style="{ '--chart-h': `${height}px` }" @mousemove="onMove" @mouseleave="active = -1">
      <svg v-if="boxWidth > 0 && boxHeight > 0" :viewBox="`0 0 ${boxWidth} ${boxHeight}`" role="img" :aria-label="bars.length ? '测试趋势图' : '趋势图'">
        <!-- 网格与左轴刻度（次数） -->
        <g v-for="tick in leftTicks" :key="`l${tick}`">
          <line :x1="PAD.left" :x2="boxWidth - (hasLines ? PAD.right : 12)" :y1="yLeft(tick)" :y2="yLeft(tick)" class="grid" />
          <text :x="PAD.left - 8" :y="yLeft(tick) + 4" class="axis" text-anchor="end">{{ fmtInt(tick) }}</text>
        </g>
        <!-- 右轴刻度（比率） -->
        <template v-if="hasLines">
          <text v-for="tick in rightTicks" :key="`r${tick}`" :x="boxWidth - PAD.right + 8" :y="yRight(tick) + 4" class="axis">{{ tick }}%</text>
          <line :x1="boxWidth - PAD.right + 2" :x2="boxWidth - PAD.right + 2" :y1="PAD.top" :y2="yRight(0)" class="axis-line" />
        </template>
        <!-- 柱：堆叠 -->
        <template v-for="(_label, index) in labels" :key="`b${index}`">
          <rect
            v-for="(block, part) in stacks(index)"
            :key="part"
            class="bar"
            :x="block.x" :y="block.y" :width="barWidth" :height="block.h" :rx="1.5"
            :fill="block.color" :opacity="active < 0 || active === index ? 1 : 0.45"
          />
        </template>
        <!-- 线：比率 -->
        <path v-for="series in lines" :key="series.key" class="line" :stroke="series.color" :d="linePath(series.values)" />
        <circle
          v-for="dot in dots" :key="`${dot.key}-${dot.index}`" class="dot"
          :cx="center(dot.index)" :cy="yRight(dot.value)" :r="active === dot.index ? 4.5 : 2.6"
          :fill="dot.color" :stroke="active === dot.index ? '#e8f1ff' : 'none'"
        />
        <!-- 悬停指示线 -->
        <line v-if="active >= 0" :x1="center(active)" :x2="center(active)" :y1="PAD.top" :y2="yRight(0)" class="cursor" />
        <!-- 横轴标签 -->
        <text
          v-for="(label, index) in labels"
          :key="`x${index}`"
          v-show="index % labelEvery === 0"
          :x="center(index)" :y="boxHeight - 7" class="axis" text-anchor="middle"
        >{{ label }}</text>
      </svg>
    </div>
    <div v-if="tooltip" class="chart-tip" :style="tooltip.style">
      <b>{{ tooltip.label }}</b>
      <div v-for="row in tooltip.rows" :key="row.name"><span><i :style="{ '--dot': row.color }" />{{ row.name }}</span><span>{{ row.text }}</span></div>
    </div>
    <div v-if="bars.length || lines.length" class="chart-legend">
      <span v-for="series in bars" :key="series.key"><i :style="{ '--dot': series.color }" />{{ series.name }}</span>
      <span v-for="series in lines" :key="series.key"><i class="line" :style="{ '--dot': series.color }" />{{ series.name }}</span>
    </div>
  </div>
</template>

<style scoped>
.chart-box { position: relative; height: var(--chart-h, 220px); }
svg text.axis { fill: var(--chart-axis); font-size: 10.5px; font-family: var(--font-mono); }
.grid { stroke: var(--chart-grid); stroke-width: 1; }
.axis-line { stroke: var(--chart-grid); }
.bar { shape-rendering: geometricPrecision; }
.line { fill: none; stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
.cursor { stroke: var(--primary); stroke-width: 1; stroke-dasharray: 3 3; opacity: .6; }
</style>
