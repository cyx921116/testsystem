<script setup lang="ts">
/** 点动联动的小 CNC 等距模型：工作台移动机型 —— X/Y 由工作台反向运动实现、Z 由主轴升降、A 为台面卡盘旋转。
 *  刀尖三色轴矢量恒为刀具系（ISO 841），虚线把刀尖投影到工件表面，点动时对应轴高亮、运动部件平滑过渡。 */
import { computed } from "vue";

const props = defineProps<{ x: number; y: number; z: number; a: number; busy: string | null; frame: "table" | "tool" }>();

/** 标称行程内的示意映射（超限贴边，真实值见坐标卡），与俯视图/Z 标尺同一套约定 */
const TRAVEL = { x: 240, y: 180, z: 80 };
function clampSym(value: number): number {
  return Math.max(-1, Math.min(1, value));
}
const sx = computed(() => clampSym(props.x / TRAVEL.x) * 34);
const sy = computed(() => clampSym(props.y / TRAVEL.y) * 26);
const sz = computed(() => clampSym(props.z / TRAVEL.z) * 24);
/** 等距投影：X+ 右下、Y+ 右上（远离操作者）、Z+ 上 */
function iso(dx: number, dy: number, dz: number): [number, number] {
  return [(dx + dy) * 0.866, (dx - dy) * 0.5 - dz];
}
/** 工作台物理位移 = 刀具相对位移的反向 */
const tableDelta = computed(() => iso(-sx.value, -sy.value, 0));
const tableTransform = computed(() => `translate(${tableDelta.value[0].toFixed(2)}px, ${tableDelta.value[1].toFixed(2)}px)`);
const spindleTransform = computed(() => `translate(0px, ${(-sz.value).toFixed(2)}px)`);
const tip = computed<[number, number]>(() => [160, 118 - sz.value]);
const dropTarget = computed<[number, number]>(() => [160 + tableDelta.value[0], 132 + tableDelta.value[1]]);
/** A 轴卡盘标记点：椭圆轨道参数角，直观看出旋转 */
const chuckDot = computed<[number, number]>(() => {
  const rad = (props.a * Math.PI) / 180;
  return [116 + 14 * Math.cos(rad), 146 + 7 * Math.sin(rad)];
});
const busyAxis = computed(() => (props.busy ? props.busy[0] : null));
const busySign = computed(() => (props.busy?.endsWith("+") ? 1 : -1));
/** 点动中工作台的物理运动方向箭头（X/Y 与固件符号反向） */
const physArrow = computed<[number, number] | null>(() => {
  if (busyAxis.value !== "X" && busyAxis.value !== "Y") return null;
  const [dx, dy] = busyAxis.value === "X" ? iso(-busySign.value, 0, 0) : iso(0, -busySign.value, 0);
  const len = Math.hypot(dx, dy) || 1;
  return [(dx / len) * 24, (dy / len) * 24];
});
const physFrom = computed<[number, number]>(() => [160 + tableDelta.value[0], 178 + tableDelta.value[1]]);
function fmt(value: number): string {
  return Number.isFinite(value) ? value.toFixed(2) : "—";
}
</script>

<template>
  <div class="cnc-model">
    <svg viewBox="0 0 320 240" aria-label="CNC 等距示意模型：随点动实时运动">
      <!-- 底座 -->
      <polygon points="56,162 160,110 264,162 160,214" fill="var(--surface-3)" stroke="var(--border-strong)" />
      <polygon points="56,162 160,214 160,224 56,172" fill="var(--surface-2)" stroke="var(--border)" />
      <polygon points="264,162 160,214 160,224 264,172" fill="var(--surface-2)" stroke="var(--border)" />
      <!-- 龙门框架（固定） -->
      <rect x="74" y="84" width="12" height="66" rx="2" fill="var(--surface-3)" stroke="var(--border-strong)" />
      <rect x="234" y="84" width="12" height="66" rx="2" fill="var(--surface-3)" stroke="var(--border-strong)" />
      <rect x="74" y="70" width="172" height="14" rx="3" fill="var(--surface-3)" stroke="var(--border-strong)" />
      <!-- 工作台 + 工件 + A 卡盘：随 X/Y 物理反向移动 -->
      <g class="cm-table" :style="{ transform: tableTransform }">
        <polygon points="88,140 160,104 232,140 160,176" fill="var(--input-bg)" stroke="var(--border-strong)" />
        <polygon points="88,140 160,176 160,184 88,148" fill="var(--surface-2)" stroke="var(--border)" />
        <polygon points="232,140 160,176 160,184 232,148" fill="var(--surface-2)" stroke="var(--border)" />
        <line x1="104" y1="140" x2="160" y2="112" stroke="var(--border)" stroke-dasharray="2 3" />
        <line x1="160" y1="168" x2="216" y2="140" stroke="var(--border)" stroke-dasharray="2 3" />
        <!-- 工件 -->
        <polygon points="134,132 160,119 186,132 160,145" fill="var(--primary-soft)" stroke="var(--primary-border)" />
        <polygon points="134,132 160,145 160,153 134,140" fill="var(--surface-2)" stroke="var(--border)" />
        <polygon points="186,132 160,145 160,153 186,140" fill="var(--surface-2)" stroke="var(--border)" />
        <!-- A 轴卡盘 -->
        <ellipse cx="116" cy="146" rx="18" ry="9" fill="var(--surface-3)" :stroke="busyAxis === 'A' ? 'var(--accent)' : 'var(--border-strong)'" :stroke-width="busyAxis === 'A' ? 1.8 : 1" />
        <line x1="116" y1="146" :x2="chuckDot[0]" :y2="chuckDot[1]" :stroke="busyAxis === 'A' ? 'var(--accent)' : 'var(--text-3)'" stroke-width="1.4" />
        <circle :cx="chuckDot[0]" :cy="chuckDot[1]" r="2.4" fill="var(--accent)" />
        <ellipse cx="116" cy="146" rx="3.5" ry="1.8" fill="var(--text-3)" />
        <!-- 点动中：工作台物理运动方向 -->
        <g v-if="physArrow" class="cm-phys">
          <line :x1="physFrom[0]" :y1="physFrom[1]" :x2="physFrom[0] + physArrow[0]" :y2="physFrom[1] + physArrow[1]" stroke="var(--primary)" stroke-width="2" />
          <circle :cx="physFrom[0] + physArrow[0]" :cy="physFrom[1] + physArrow[1]" r="2.6" fill="var(--primary)" />
        </g>
      </g>
      <!-- 刀尖投影：虚线 + 工件表面十字，随工作台移动 -->
      <line :x1="tip[0]" :y1="tip[1]" :x2="dropTarget[0]" :y2="dropTarget[1]" stroke="var(--text-4)" stroke-dasharray="3 3" />
      <g :style="{ transform: `translate(${tableDelta[0].toFixed(2)}px, ${tableDelta[1].toFixed(2)}px)` }" class="cm-table">
        <line x1="150" y1="127" x2="170" y2="137" stroke="var(--primary)" stroke-width="1.2" />
        <line x1="150" y1="137" x2="170" y2="127" stroke="var(--primary)" stroke-width="1.2" />
      </g>
      <!-- 主轴 + 刀具 + 刀尖三色轴矢量：随 Z 升降，矢量恒为刀具系 -->
      <g class="cm-spindle" :style="{ transform: spindleTransform }">
        <rect x="146" y="56" width="28" height="32" rx="3" fill="var(--surface-3)" :stroke="busyAxis === 'Z' ? 'var(--running)' : 'var(--border-strong)'" :stroke-width="busyAxis === 'Z' ? 1.8 : 1" />
        <rect x="154" y="88" width="12" height="8" rx="2" fill="var(--surface-2)" stroke="var(--border-strong)" />
        <line x1="160" y1="96" x2="160" y2="110" stroke="var(--text-2)" stroke-width="3" />
        <polygon points="156,110 164,110 160,118" fill="var(--text-2)" />
        <g class="cm-triad">
          <line x1="170" y1="112" x2="198" y2="128" stroke="var(--fail)" :stroke-width="busyAxis === 'X' ? 2.4 : 1.5" :opacity="busyAxis === 'X' ? 1 : .8" />
          <polygon points="202,130 194,128.5 197,123.5" fill="var(--fail)" />
          <text x="205" y="134" fill="var(--fail)" font-size="8.5" font-weight="700">X+</text>
          <line x1="170" y1="112" x2="198" y2="96" stroke="var(--pass)" :stroke-width="busyAxis === 'Y' ? 2.4 : 1.5" :opacity="busyAxis === 'Y' ? 1 : .8" />
          <polygon points="202,94 194,95.5 197,100.5" fill="var(--pass)" />
          <text x="205" y="94" fill="var(--pass)" font-size="8.5" font-weight="700">Y+</text>
          <line x1="170" y1="112" x2="170" y2="82" stroke="var(--running)" :stroke-width="busyAxis === 'Z' ? 2.4 : 1.5" :opacity="busyAxis === 'Z' ? 1 : .8" />
          <polygon points="170,78 166.5,86 173.5,86" fill="var(--running)" />
          <text x="174" y="82" fill="var(--running)" font-size="8.5" font-weight="700">Z+</text>
        </g>
      </g>
    </svg>
    <div class="cm-chips num">
      <span><i style="background: var(--fail)" />X {{ fmt(x) }}</span>
      <span><i style="background: var(--pass)" />Y {{ fmt(y) }}</span>
      <span><i style="background: var(--running)" />Z {{ fmt(z) }}</span>
      <span><i style="background: var(--accent)" />A {{ fmt(a) }}°</span>
    </div>
    <p class="cm-note">{{ frame === "table" ? "工作台移动机型：X/Y 由工作台反向运动实现，Z 主轴升降，A 台面卡盘；轴矢量恒为刀具系。" : "刀具系视角：箭头为刀具相对工件方向；工作台实际移动与 X/Y 箭头反向。" }}</p>
  </div>
</template>

<style scoped>
.cnc-model { position: relative; min-width: 0; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-2); padding: 6px 8px 8px; }
.cnc-model svg { display: block; width: 100%; height: auto; }
.cm-table, .cm-spindle { transition: transform .25s ease-out; }
.cm-chips { position: absolute; top: 8px; right: 8px; display: flex; flex-direction: column; gap: 2px; padding: 5px 7px; border: 1px solid var(--border); border-radius: 7px; background: var(--surface-glass); backdrop-filter: blur(6px); font-size: 10.5px; color: var(--text-2); }
.cm-chips span { display: flex; align-items: center; gap: 5px; white-space: nowrap; }
.cm-chips i { width: 6px; height: 6px; border-radius: 2px; flex: none; }
.cm-note { margin: 4px 2px 0; color: var(--text-4); font-size: 10px; line-height: 1.55; }
@media (prefers-reduced-motion: reduce) {
  .cm-table, .cm-spindle { transition: none; }
}
</style>