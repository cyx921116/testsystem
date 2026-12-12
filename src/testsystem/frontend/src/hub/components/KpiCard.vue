<script setup lang="ts">
/**
 * 指标卡：标签 + 大号等宽数字 + 单位 + 一行说明（与上一周期的对比等）。
 * 数值变化时滚动到新值；null 显示 “—”（“还没有数据”和 0 不是一回事）。
 * 传 ``text`` 时直接显示这段文字（时长这类不好滚动的量）。
 */
import { computed, toRef } from "vue";
import { fmtInt } from "../format";
import { useCountUp } from "../composables/usePolling";

const props = withDefaults(defineProps<{
  label: string;
  value?: number | null;
  /** 直接显示的文字（优先于 value） */
  text?: string;
  unit?: string;
  /** 数字下面的一行说明 */
  sub?: string;
  /** 说明里的对比数字 */
  delta?: string;
  /** 对比数字的颜色：好（绿）/ 坏（红）/ 提醒（黄）/ 持平 */
  tone?: "up" | "down" | "warn" | "flat";
  /** 卡片顶线与色点的颜色（CSS 颜色值） */
  accent?: string;
  /** 保留的小数位 */
  digits?: number;
  /** 还没有拿到数据：数字位置显示骨架条 */
  loading?: boolean;
}>(), { value: undefined, text: "", unit: "", sub: "", delta: "", tone: "flat", accent: "", digits: 0, loading: false });

const shown = useCountUp(toRef(props, "value"));
/** 没有数据（数字位显示灰色的“—”）；用文字的卡片（``text``）不算 */
const blank = computed(() => !props.text && (props.value === null || props.value === undefined));
const numberText = computed(() => {
  if (blank.value) return "—";
  return props.digits > 0 ? shown.value.toFixed(props.digits) : fmtInt(shown.value);
});
const style = computed(() => ({
  ...(props.accent ? { "--tone": props.accent } : {}),
  "--text-em": textEm.value,
}));
/**
 * 文字大约有几个字宽（中文算 1、数字和字母约 0.66），写进 --text-em；样式里按卡片宽度缩小字号——
 * 两个数并排（“43.8% / 43.8%”）或数字很长时不会折行。数字按最终值算（不跟着滚动动画变），动画过程中字号不跳。
 */
const textEm = computed(() => {
  const number = props.value;
  const raw = props.text || (number === null || number === undefined ? "—" : props.digits > 0 ? number.toFixed(props.digits) : fmtInt(number));
  const width = (value: string, latin: number) => {
    let em = 0;
    for (const char of value) em += char.charCodeAt(0) > 0x2e7f ? 1.08 : char === " " ? 0.34 : latin;
    return em;
  };
  return Math.max(width(raw, 0.66) + (props.text ? 0 : width(props.unit, 0.66) * 0.6), 1).toFixed(2);
});
</script>

<template>
  <div class="kpi" :style="style">
    <div class="kpi-label"><i />{{ label }}</div>
    <div v-if="loading" class="kpi-value"><span class="skeleton-line kpi-skeleton" /></div>
    <div v-else class="kpi-value" :class="{ blank }">{{ text || numberText }}<span v-if="unit && !blank" class="kpi-unit">{{ unit }}</span></div>
    <div v-if="!loading && (sub || delta)" class="kpi-sub">
      <span v-if="delta" class="kpi-delta" :class="tone">较上期 {{ delta }}</span>
      <span>{{ sub }}</span>
    </div>
    <div v-else class="kpi-sub" />
  </div>
</template>

<style scoped>
.kpi-skeleton { width: 62%; height: 26px; margin: 4px 0 3px; }
</style>
