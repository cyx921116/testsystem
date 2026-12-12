<script setup lang="ts">
/**
 * 仪表环：一个比率（良率、一次通过率、达成率…）占 270° 的弧，环心是大号数字。
 * 颜色按目标判断：不低于 ``good`` 绿、不低于 ``warn`` 黄、再低红；没有数据显示灰环加 “—”。
 */
import { computed } from "vue";
import { fmtPct } from "../format";

const props = withDefaults(defineProps<{
  value: number | null | undefined;
  label: string;
  sub?: string;
  good?: number;
  warn?: number;
  size?: number;
}>(), { sub: "", good: 98, warn: 95, size: 150 });

const SWEEP = Math.PI * 1.5;
const START = Math.PI * 0.75;
const blank = computed(() => props.value === null || props.value === undefined || Number.isNaN(props.value));
const current = computed(() => (blank.value ? 0 : Number(props.value)));
const ratio = computed(() => Math.min(1, Math.max(0, current.value / 100)));
const tone = computed(() => (blank.value ? "var(--c-slate)" : current.value >= props.good ? "var(--pass)" : current.value >= props.warn ? "var(--c-amber)" : "var(--fail)"));

function arc(fraction: number): string {
  const radius = props.size / 2 - 12;
  const middle = props.size / 2;
  const point = (angle: number) => `${(middle + radius * Math.cos(angle)).toFixed(2)} ${(middle + radius * Math.sin(angle)).toFixed(2)}`;
  // 比率为 0 时起止点重合画不出弧：给一个极小的角度
  const end = START + Math.max(SWEEP * fraction, 0.0001);
  return `M${point(START)}A${radius} ${radius} 0 ${SWEEP * fraction > Math.PI ? 1 : 0} 1 ${point(end)}`;
}
</script>

<template>
  <div class="gauge" :style="{ width: `${size}px`, '--tone': tone }">
    <svg :viewBox="`0 0 ${size} ${size}`" role="img" :aria-label="`${label} ${blank ? '暂无' : fmtPct(value)}`">
      <path :d="arc(1)" fill="none" stroke="rgba(96, 156, 255, .13)" stroke-width="11" stroke-linecap="round" />
      <path v-if="!blank" :d="arc(ratio)" fill="none" stroke="var(--tone)" stroke-width="11" stroke-linecap="round" />
    </svg>
    <div class="gauge-center">
      <strong class="num" :class="{ blank }">{{ fmtPct(value) }}</strong>
      <span>{{ label }}</span>
    </div>
    <p v-if="sub">{{ sub }}</p>
  </div>
</template>

<style scoped>
.gauge { position: relative; display: flex; flex-direction: column; align-items: center; }
svg { display: block; width: 100%; height: auto; }
.gauge-center {
  position: absolute;
  inset: 0 0 auto;
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding-bottom: 14px;
  pointer-events: none;
}
.gauge-center strong { color: var(--tone); font-family: var(--font-mono); font-size: 27px; font-weight: 700; line-height: 1.1; }
.gauge-center strong.blank { color: var(--text-4); }
.gauge-center span { margin-top: 2px; color: var(--text-2); font-size: 12.5px; }
.gauge p { margin: -12px 0 0; color: var(--text-3); font-size: 11.5px; text-align: center; }
</style>
