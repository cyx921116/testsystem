<script setup lang="ts">
/**
 * 测量值序列图（测试项 SPC、老化监控变量）：样本折线 + 规格 / 控制限。
 *
 * - LSL / USL：红色虚线（超出去就是不良）；
 * - 名义值：灰点线；均值：青色点划线；
 * - 均值 ±3σ：淡青色带（``mean`` / ``sigma`` 给整条序列的；``bands`` 给逐点变化的，画均值趋势用）；
 * - 样本点：正常青色，超出规格或状态为 FAIL 的点标红。
 */
import { computed, ref } from "vue";
import { fmtNum } from "../format";
import { useElementSize } from "../composables/useSize";

const props = withDefaults(defineProps<{
  points: { at?: string; cycle?: number; value: number; status?: string }[];
  lsl?: number | null;
  usl?: number | null;
  nominal?: number | null;
  mean?: number | null;
  sigma?: number | null;
  /** 逐点变化的上下界（与 points 等长）：均值趋势的 ±3σ 带 */
  bands?: { lower: (number | null)[]; upper: (number | null)[] }[];
  /** 每个点的名称（悬停提示用）；没有时依次用时间 / 轮次 / 序号 */
  labels?: string[];
  /** 纵轴数字的小数位；不传按范围自动 */
  digits?: number | null;
  height?: number;
}>(), { lsl: null, usl: null, nominal: null, mean: null, sigma: null, bands: () => [], labels: () => [], digits: null, height: 230 });

const root = ref<HTMLElement | null>(null);
// 实测的宽高不能叫 width / height：会和同名的 height 属性（图表高度）在模板里撞名，
// 以前 --chart-h 取到的是实测值（容器高度又来自它，恒为 0），图永远画不出来
const { width: boxWidth, height: boxHeight } = useElementSize(root);
const active = ref(-1);

const PAD = { top: 14, right: 70, bottom: 26, left: 60 };
const plotWidth = computed(() => Math.max(10, boxWidth.value - PAD.left - PAD.right));
const plotHeight = computed(() => Math.max(10, boxHeight.value - PAD.top - PAD.bottom));
const count = computed(() => Math.max(props.points.length, 2));

/** 整条序列的均值 ±3σ */
const band = computed(() => ({
  upper: props.mean !== null && props.sigma !== null ? props.mean + 3 * props.sigma : null,
  lower: props.mean !== null && props.sigma !== null ? props.mean - 3 * props.sigma : null,
}));

/** 纵轴范围：样本与各条限值、带子都要看得见，上下留 8% 的空 */
const bounds = computed(() => {
  const values: number[] = props.points.map((point) => Number(point.value));
  for (const limit of [props.lsl, props.usl, props.nominal, band.value.upper, band.value.lower]) {
    if (limit !== null && limit !== undefined && Number.isFinite(limit)) values.push(limit);
  }
  for (const entry of props.bands) {
    for (const value of [...entry.lower, ...entry.upper]) {
      if (value !== null && value !== undefined && Number.isFinite(value)) values.push(value);
    }
  }
  if (!values.length) return { min: 0, max: 1 };
  let min = Math.min(...values);
  let max = Math.max(...values);
  if (min === max) {
    min -= Math.abs(min) * 0.1 || 1;
    max += Math.abs(max) * 0.1 || 1;
  }
  const padding = (max - min) * 0.08;
  return { min: min - padding, max: max + padding };
});

const digits = computed(() => {
  if (props.digits !== null) return props.digits;
  const span = bounds.value.max - bounds.value.min;
  return span >= 100 ? 1 : span >= 1 ? 2 : span >= 0.01 ? 4 : 6;
});
const ticks = computed(() => {
  const step = (bounds.value.max - bounds.value.min) / 4;
  return [0, 1, 2, 3, 4].map((index) => bounds.value.min + step * index);
});

const y = (value: number) => PAD.top + plotHeight.value - ((value - bounds.value.min) / (bounds.value.max - bounds.value.min)) * plotHeight.value;
const x = (index: number) => PAD.left + (plotWidth.value / (count.value - 1)) * index;

const path = computed(() => props.points.map((point, index) => `${index ? "L" : "M"}${x(index).toFixed(1)} ${y(point.value).toFixed(1)}`).join(""));

/** 逐点变化的带子：上沿从左到右、下沿从右到左围成一块 */
function bandPath(lower: (number | null)[], upper: (number | null)[]): string {
  const top: string[] = [];
  const bottom: string[] = [];
  props.points.forEach((_point, index) => {
    const up = upper[index];
    const low = lower[index];
    if (up === null || up === undefined || low === null || low === undefined) return;
    top.push(`${x(index).toFixed(1)} ${y(up).toFixed(1)}`);
    bottom.push(`${x(index).toFixed(1)} ${y(low).toFixed(1)}`);
  });
  if (top.length < 2) return "";
  return `M${top.join("L")}L${bottom.reverse().join("L")}Z`;
}
const bandPaths = computed(() => props.bands.map((entry) => bandPath(entry.lower, entry.upper)));

function outOfSpec(point: { value: number }): boolean {
  return (props.lsl !== null && point.value < props.lsl) || (props.usl !== null && point.value > props.usl);
}
const limitLabel = (value: number | null | undefined) => (value === null || value === undefined ? "" : fmtNum(value, digits.value));

/** 画在图上的几条限值：规格限是红线，名义值是灰点线（没有给的限值不画） */
interface DrawnLimit { name: string; value: number; soft: boolean }
const limits = computed<DrawnLimit[]>(() =>
  [
    { name: "USL", value: props.usl, soft: false },
    { name: "名义", value: props.nominal, soft: true },
    { name: "LSL", value: props.lsl, soft: false },
  ].filter((limit): limit is DrawnLimit => limit.value !== null && limit.value !== undefined));

const tooltip = computed(() => {
  const index = active.value;
  const point = props.points[index];
  if (!point) return null;
  const title = props.labels[index] ?? (point.at
    ? new Date(point.at).toLocaleString("zh-CN", { hour12: false })
    : point.cycle !== undefined ? `第 ${point.cycle} 轮` : `第 ${index + 1} 个`);
  return {
    title,
    value: fmtNum(point.value, digits.value),
    status: point.status || (outOfSpec(point) ? "FAIL" : "PASS"),
    style: { left: `${Math.min(Math.max(x(index) + 12, PAD.left), Math.max(PAD.left, boxWidth.value - 190))}px`, top: `${PAD.top}px` },
  };
});

function onMove(event: MouseEvent) {
  const rect = (event.currentTarget as HTMLElement).getBoundingClientRect();
  const local = event.clientX - rect.left - PAD.left;
  const index = Math.round((local / plotWidth.value) * (count.value - 1));
  active.value = index >= 0 && index < props.points.length ? index : -1;
}
</script>

<template>
  <div class="chart">
    <div ref="root" class="band-box" :style="{ '--chart-h': `${height}px` }" @mousemove="onMove" @mouseleave="active = -1">
      <svg v-if="boxWidth > 0 && boxHeight > 0" :viewBox="`0 0 ${boxWidth} ${boxHeight}`" role="img" aria-label="测量值序列图">
        <g v-for="(tick, index) in ticks" :key="index">
          <line :x1="PAD.left" :x2="boxWidth - PAD.right" :y1="y(tick)" :y2="y(tick)" class="grid" />
          <text :x="PAD.left - 8" :y="y(tick) + 4" class="axis" text-anchor="end">{{ fmtNum(tick, digits) }}</text>
        </g>
        <!-- 波动范围：整条的 ±3σ / 逐点变化的带子 -->
        <rect
          v-if="band.upper !== null && band.lower !== null" class="band" :x="PAD.left" :y="y(band.upper)"
          :width="plotWidth" :height="Math.max(y(band.lower) - y(band.upper), 1)"
        />
        <path v-for="(d, index) in bandPaths" :key="index" v-show="d" class="band" :d="d" />
        <!-- 规格限 / 名义值 / 均值 -->
        <g v-for="limit in limits" :key="limit.name">
          <line :x1="PAD.left" :x2="boxWidth - PAD.right" :y1="y(limit.value)" :y2="y(limit.value)" class="limit" :class="{ soft: limit.soft }" />
          <text :x="boxWidth - PAD.right + 6" :y="y(limit.value) + 4" class="limit-text" :class="{ soft: limit.soft }">{{ limit.name }} {{ limitLabel(limit.value) }}</text>
        </g>
        <g v-if="mean !== null">
          <line :x1="PAD.left" :x2="boxWidth - PAD.right" :y1="y(mean)" :y2="y(mean)" class="mean" />
          <text :x="boxWidth - PAD.right + 6" :y="y(mean) + 4" class="limit-text mean-text">均值 {{ limitLabel(mean) }}</text>
        </g>
        <!-- 样本 -->
        <path :d="path" class="line" />
        <circle
          v-for="(point, index) in points" :key="index" class="dot"
          :cx="x(index)" :cy="y(point.value)" :r="active === index ? 5 : points.length > 400 ? 1.6 : 2.6"
          :fill="point.status === 'FAIL' || outOfSpec(point) ? 'var(--fail)' : 'var(--c-cyan)'"
          :stroke="active === index ? '#e8f1ff' : 'none'"
        />
        <line v-if="active >= 0" :x1="x(active)" :x2="x(active)" :y1="PAD.top" :y2="boxHeight - PAD.bottom" class="cursor" />
      </svg>
    </div>
    <div v-if="tooltip" class="chart-tip" :style="tooltip.style">
      <b>{{ tooltip.title }}</b>
      <div><span>测量值</span><span>{{ tooltip.value }}</span></div>
      <div><span>判定</span><span :style="{ color: tooltip.status === 'FAIL' ? 'var(--fail)' : 'var(--pass)' }">{{ tooltip.status === "FAIL" ? "不良" : "合格" }}</span></div>
    </div>
  </div>
</template>

<style scoped>
.band-box { position: relative; height: var(--chart-h, 230px); }
svg text { font-size: 10.5px; font-family: var(--font-mono); }
text.axis { fill: var(--chart-axis); }
.grid { stroke: var(--chart-grid); }
.band { fill: var(--primary-soft); }
path.band { fill: rgba(34, 211, 238, .1); stroke: none; }
.limit { stroke: var(--fail); stroke-width: 1.2; stroke-dasharray: 5 4; }
.limit.soft { stroke: var(--text-3); stroke-dasharray: 2 4; }
.mean { stroke: var(--c-cyan); stroke-width: 1; stroke-dasharray: 6 4; opacity: .8; }
.limit-text { fill: var(--fail); font-size: 10px; }
.limit-text.soft { fill: var(--text-3); }
.limit-text.mean-text { fill: var(--c-cyan); }
.line { fill: none; stroke: var(--c-cyan); stroke-width: 1.8; stroke-linejoin: round; }
.cursor { stroke: var(--primary); stroke-width: 1; stroke-dasharray: 3 3; opacity: .6; }
</style>
