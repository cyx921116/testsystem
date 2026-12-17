<script setup lang="ts">
/**
 * 环形占比：各项占总体多少（产品分布、维修结果…）。中间是总数，右边图例带数量与占比。
 * 全部为 0 时只画一圈底环，由面板的空状态说明“没有数据”。
 */
import { computed, useAttrs } from "vue";
import { fmtInt, fmtPct } from "../format";

const props = withDefaults(defineProps<{
  items: { name: string; value: number; color?: string; /** 点图例时交回页面的标识（如产品型号） */ key?: string }[];
  /** 环心的说明（如“测试次数”） */
  centerLabel?: string;
  size?: number;
}>(), { centerLabel: "", size: 168 });

/** 监听了 select 时图例可点（点一项 = 按它筛选） */
const emit = defineEmits<{ select: [key: string] }>();
const attrs = useAttrs();
const clickable = computed(() => typeof attrs.onSelect === "function");

const PALETTE = ["var(--c-cyan)", "var(--c-blue)", "var(--c-violet)", "var(--c-green)", "var(--c-amber)", "var(--c-rose)", "var(--c-slate)"];
const total = computed(() => props.items.reduce((sum, item) => sum + Number(item.value || 0), 0));
const hasData = computed(() => total.value > 0);

/** 环上的一段：角度从正上方（-90°）顺时针走；各项之间留一点缝 */
const slices = computed(() => {
  let angle = -Math.PI / 2;
  const radius = props.size / 2 - 14;
  const middle = props.size / 2;
  return props.items.map((item, index) => {
    const share = hasData.value ? Number(item.value || 0) / total.value : 0;
    const span = share * Math.PI * 2;
    const gap = hasData.value ? Math.min(0.035, span * 0.25) : 0;
    const start = angle + gap / 2;
    const end = angle + span - gap / 2;
    angle += span;
    const point = (radians: number) => `${(middle + radius * Math.cos(radians)).toFixed(2)} ${(middle + radius * Math.sin(radians)).toFixed(2)}`;
    const visible = share > 0 && end > start;
    return {
      key: item.key ?? item.name,
      name: item.name,
      value: Number(item.value || 0),
      share,
      color: item.color || PALETTE[index % PALETTE.length],
      d: visible ? `M${point(start)}A${radius} ${radius} 0 ${span > Math.PI ? 1 : 0} 1 ${point(end)}` : "",
    };
  });
});
</script>

<template>
  <div class="donut">
    <div class="donut-ring" :style="{ width: `${size}px`, height: `${size}px` }">
      <svg :viewBox="`0 0 ${size} ${size}`" role="img" aria-label="占比图">
        <circle
          :cx="size / 2" :cy="size / 2" :r="size / 2 - 14" fill="none"
          stroke="rgba(96, 156, 255, .12)" stroke-width="18"
        />
        <path
          v-for="slice in slices" :key="slice.name" v-show="slice.d" :d="slice.d"
          fill="none" :stroke="slice.color" stroke-width="18" stroke-linecap="butt"
        />
        <circle :cx="size / 2" :cy="size / 2" :r="size / 2 - 25" fill="none" stroke="var(--border)" stroke-width="1" />
      </svg>
      <div class="donut-center">
        <strong class="num">{{ fmtInt(total) }}</strong>
        <span>{{ centerLabel }}</span>
      </div>
    </div>
    <ul class="donut-legend">
      <li
        v-for="slice in slices" :key="slice.key" :class="{ clickable }" :title="clickable ? '点击只看这一项' : slice.name"
        @click="clickable && emit('select', slice.key)"
      >
        <i :style="{ background: slice.color }" />
        <span class="name">{{ slice.name || "（未填）" }}</span>
        <b class="num">{{ fmtInt(slice.value) }}</b>
        <em class="num">{{ fmtPct(hasData ? slice.share * 100 : null) }}</em>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.donut { display: flex; align-items: center; justify-content: center; flex-wrap: wrap; gap: 12px 18px; min-height: 0; }
.donut-ring { position: relative; flex: none; }
.donut-ring svg { display: block; width: 100%; height: 100%; }
.donut-center {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  pointer-events: none;
}
.donut-center strong { color: var(--text); font-family: var(--font-mono); font-size: 26px; font-weight: 700; line-height: 1.1; }
.donut-center span { color: var(--text-3); font-size: 11.5px; }
.donut-legend { flex: 1 1 150px; min-width: 120px; margin: 0; padding: 0; list-style: none; display: flex; flex-direction: column; gap: 6px; font-size: 12.5px; }
.donut-legend li { display: grid; grid-template-columns: 9px minmax(0, 1fr) auto auto; align-items: center; gap: 8px; border-radius: 4px; }
.donut-legend li.clickable { cursor: pointer; }
.donut-legend li.clickable:hover .name { color: var(--primary-strong); }
.donut-legend i { width: 9px; height: 9px; border-radius: 2px; }
.donut-legend .name { overflow: hidden; color: var(--text-2); text-overflow: ellipsis; white-space: nowrap; }
.donut-legend b { color: var(--text); font-weight: 600; }
.donut-legend em { width: 52px; color: var(--text-3); font-style: normal; text-align: right; }
</style>
