<script setup lang="ts">
/** 通用多序列折线图（手写 SVG）：横轴为点序号/自定义标签，支持参考线（如 ±公差线）、断点、悬停读数。 */
import { computed, onMounted, onUnmounted, ref } from "vue";
import { chartDomain, sampleIndices, type ResolvedItemChartRefLine, type ResolvedItemChartSeries } from "../lib/itemCharts";

const props = defineProps<{
  series: ResolvedItemChartSeries[];
  labels?: string[];
  refLines?: ResolvedItemChartRefLine[];
  unit?: string;
  height?: number;
}>();

const PAD = { left: 66, right: 24, top: 16, bottom: 38 };
const container = ref<HTMLElement | null>(null);
const width = ref(820);
const hoverIndex = ref<number | null>(null);
let observer: ResizeObserver | null = null;

onMounted(() => {
  observer = new ResizeObserver((entries) => {
    width.value = Math.max(420, Math.floor(entries[0].contentRect.width));
  });
  if (container.value) observer.observe(container.value);
});
onUnmounted(() => observer?.disconnect());

const height = computed(() => props.height ?? 290);
const innerW = computed(() => Math.max(80, width.value - PAD.left - PAD.right));
const innerH = computed(() => height.value - PAD.top - PAD.bottom);
const count = computed(() => props.series.reduce((max, s) => Math.max(max, Array.isArray(s.points) ? s.points.length : 0), 0));

const domain = computed(() => chartDomain(props.series, props.refLines));
const safeRefLines = computed(() => (props.refLines || []).filter((r) => r && Number.isFinite(r.value)));

function xPos(i: number): number {
  return PAD.left + (count.value > 1 ? (i / (count.value - 1)) * innerW.value : innerW.value / 2);
}
function yPos(v: number): number {
  const { min, max } = domain.value;
  return PAD.top + (1 - (v - min) / (max - min)) * innerH.value;
}

function fmtNum(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  if (v !== 0 && Math.abs(v) < 0.001) return v.toFixed(6);
  return String(Number(v.toPrecision(6)));
}

const yTicks = computed(() => {
  const { min, max } = domain.value;
  return Array.from({ length: 5 }, (_, i) => {
    const value = min + ((max - min) * i) / 4;
    return { value, y: yPos(value), label: fmtNum(value) };
  });
});

const xTicks = computed(() => {
  if (!count.value) return [];
  const n = count.value;
  const step = Math.max(1, Math.ceil(n / 14));
  const out: { i: number; x: number; label: string }[] = [];
  for (let i = 0; i < n; i += step) {
    out.push({ i, x: xPos(i), label: props.labels?.[i] ?? String(i + 1) });
  }
  if (out[out.length - 1]?.i !== n - 1) {
    out.push({ i: n - 1, x: xPos(n - 1), label: props.labels?.[n - 1] ?? String(n) });
  }
  return out;
});

const MAX_POLYLINE_POINTS = 1200;
const MAX_CIRCLE_POINTS = 600;

const polylines = computed(() =>
  props.series.map((s) => {
    const points = Array.isArray(s.points) ? s.points : [];
    const indices = sampleIndices(points, MAX_POLYLINE_POINTS);
    const sampled = points.length > MAX_POLYLINE_POINTS;
    const segs: string[] = [];
    let cur: string[] = [];
    for (const i of indices) {
      const v = points[i];
      if (v !== null && Number.isFinite(v)) cur.push(`${xPos(i).toFixed(1)},${yPos(v).toFixed(1)}`);
      else if (cur.length) { segs.push(cur.join(" ")); cur = []; }
    }
    if (cur.length) segs.push(cur.join(" "));
    const circles: { cx: number; cy: number }[] = [];
    if (points.length <= MAX_CIRCLE_POINTS) {
      for (let i = 0; i < points.length; i += 1) {
        const v = points[i];
        if (v !== null && Number.isFinite(v)) circles.push({ cx: xPos(i), cy: yPos(v) });
      }
    }
    return { name: s.name, color: s.color, segs, circles, sampled };
  }),
);
const hasSampled = computed(() => polylines.value.some((p) => p.sampled));

const hovered = computed(() => {
  const idx = hoverIndex.value;
  if (idx === null) return [];
  return props.series
    .map((s) => ({ name: s.name, color: s.color, value: Array.isArray(s.points) ? (s.points[idx] ?? null) : null }))
    .filter((s): s is { name: string; color: string; value: number } => typeof s.value === "number" && Number.isFinite(s.value));
});

function onMove(event: MouseEvent) {
  if (!count.value) return;
  const rect = (event.currentTarget as SVGElement).getBoundingClientRect();
  const px = (event.clientX - rect.left) * (width.value / rect.width);
  const ratio = Math.min(1, Math.max(0, (px - PAD.left) / innerW.value));
  hoverIndex.value = count.value > 1 ? Math.round(ratio * (count.value - 1)) : 0;
}
</script>

<template>
  <div ref="container" class="glc-wrap" :style="{ height: `${height}px` }">
    <svg v-if="count" :viewBox="`0 0 ${width} ${height}`" @mousemove="onMove" @mouseleave="hoverIndex = null">
      <g v-for="t in yTicks" :key="t.y">
        <line :x1="PAD.left" :x2="width - PAD.right" :y1="t.y" :y2="t.y" class="glc-grid" />
        <text :x="PAD.left - 8" :y="t.y + 3.5" class="glc-tick" text-anchor="end">{{ t.label }}</text>
      </g>
      <g v-for="t in xTicks" :key="t.i">
        <line :x1="t.x" :x2="t.x" :y1="PAD.top" :y2="height - PAD.bottom" class="glc-grid-v" />
        <text :x="t.x" :y="height - 12" class="glc-tick" text-anchor="middle">{{ t.label }}</text>
      </g>
      <template v-for="(r, ri) in safeRefLines" :key="ri">
        <line :x1="PAD.left" :x2="width - PAD.right" :y1="yPos(r.value)" :y2="yPos(r.value)" :stroke="r.color" stroke-width="1.2" stroke-dasharray="6 4" opacity="0.8" />
        <text
          :x="ri % 2 === 0 ? PAD.left + 6 : width - PAD.right - 6"
          :y="ri % 2 === 0 ? yPos(r.value) - 5 : yPos(r.value) + 13"
          class="glc-ref-label" :fill="r.color"
          :text-anchor="ri % 2 === 0 ? 'start' : 'end'"
        >{{ r.label }}</text>
      </template>
      <g v-for="p in polylines" :key="p.name">
        <polyline v-for="(seg, si) in p.segs" :key="si" :points="seg" fill="none" :stroke="p.color" stroke-width="2" stroke-linejoin="round" />
        <circle v-for="(c, ci) in p.circles" :key="ci" :cx="c.cx" :cy="c.cy" r="3" :fill="p.color" />
      </g>
      <line v-if="hoverIndex !== null" :x1="xPos(hoverIndex)" :x2="xPos(hoverIndex)" :y1="PAD.top" :y2="height - PAD.bottom" class="glc-guide" />
      <circle
        v-for="h in hovered"
        :key="h.name"
        :cx="xPos(hoverIndex ?? 0)" :cy="yPos(h.value as number)" r="4" :fill="h.color" stroke="#111" stroke-width="1"
      />
    </svg>
    <p v-else class="glc-empty">暂无曲线数据</p>
    <span v-if="hasSampled && count" class="glc-sampled">大序列已抽样显示（悬停读原始点）</span>
    <div
      v-if="hoverIndex !== null && hovered.length"
      class="glc-tip"
      :style="{ left: `${Math.min(82, Math.max(12, (xPos(hoverIndex) / width) * 100))}%` }"
    >
      <strong>{{ labels?.[hoverIndex] ? `${labels[hoverIndex]}（第 ${hoverIndex + 1} 点）` : `第 ${hoverIndex + 1} 点` }}</strong>
      <span v-for="h in hovered" :key="h.name"><i :style="{ background: h.color }" />{{ h.name }}：{{ fmtNum(h.value) }}{{ unit ? ` ${unit}` : "" }}</span>
    </div>
  </div>
</template>

<style scoped>
.glc-wrap { position: relative; width: 100%; background: var(--bg, #0b0c0f); border: 1px solid var(--border, #262a31); border-radius: 6px; color: var(--text, #f1efe9); }
.glc-wrap svg { display: block; width: 100%; height: 100%; background: transparent; }
.glc-grid { stroke: var(--border, #262a31); stroke-width: 1; stroke-dasharray: 3 5; }
.glc-grid-v { stroke: var(--border, #262a31); stroke-width: 1; stroke-dasharray: 2 6; opacity: 0.5; }
.glc-tick { fill: var(--text-3, #a5a29a); font-size: 10px; font-family: var(--mono); }
.glc-ref-label { font-size: 10px; font-family: var(--mono); }
.glc-guide { stroke: var(--text-3, #a5a29a); stroke-width: 1; stroke-dasharray: 2 3; }
.glc-empty { margin: 0; height: 100%; display: grid; place-items: center; color: var(--text-3, #a5a29a); font-size: 12px; border: 1px dashed var(--border, #262a31); border-radius: 6px; }
.glc-sampled { position: absolute; top: 4px; right: 8px; color: var(--text-3, #a5a29a); font-size: 10.5px; pointer-events: none; }
.glc-tip {
  position: absolute; top: 4px; transform: translateX(-50%);
  display: grid; gap: 2px; padding: 7px 10px; border: 1px solid var(--border-strong); border-radius: 6px;
  background: rgba(10, 11, 14, .94); box-shadow: var(--shadow-lg); font-size: 11px; white-space: nowrap; pointer-events: none; z-index: 2;
}
.glc-tip strong { color: var(--text); font-weight: 600; font-family: var(--mono); font-size: 10.5px; }
.glc-tip span { display: flex; align-items: center; gap: 6px; color: var(--text-2); font-family: var(--mono); }
.glc-tip i { width: 10px; height: 2px; border-radius: 1px; }
</style>
