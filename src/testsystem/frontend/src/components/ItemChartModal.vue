<script setup lang="ts">
/** 通用曲线弹窗：展示测试项 `charts` 配置解析出的折线图（多条曲线可点图例开关，附逐点数值表）。 */
import { computed, ref, watch } from "vue";
import type { ResolvedItemChart } from "../lib/itemCharts";
import AppModal from "./AppModal.vue";
import GenericLineChart from "./GenericLineChart.vue";

const props = defineProps<{
  open: boolean;
  title?: string;
  note?: string;
  charts: ResolvedItemChart[];
}>();
const emit = defineEmits<{ close: [] }>();

const hiddenKeys = ref<Set<string>>(new Set());
const activeTab = ref(0);
watch(() => [props.open, props.charts] as const, ([isOpen]) => {
  if (isOpen) {
    hiddenKeys.value = new Set();
    activeTab.value = 0;
  }
}, { deep: true });

function seriesKey(ci: number, name: string): string {
  return `${ci}:${name}`;
}
function toggleSeries(ci: number, name: string) {
  const next = new Set(hiddenKeys.value);
  const key = seriesKey(ci, name);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  hiddenKeys.value = next;
}

const visibleBlocks = computed(() => {
  const all = blocks.value;
  if (!all.length) return all;
  return activeTab.value >= 0 && activeTab.value < all.length ? [all[activeTab.value]] : [all[0]];
});

const MAX_TABLE_ROWS = 2000;

const blocks = computed(() =>
  (props.charts || []).map((chart, ci) => ({
    raw: chart,
    ci,
    visibleSeries: (chart.series || []).filter((s) => s && !hiddenKeys.value.has(seriesKey(ci, s.name))),
    maxLen: (Array.isArray(chart.series) ? chart.series : []).reduce(
      (max, s) => Math.max(max, s && Array.isArray(s.points) ? s.points.length : 0),
      0,
    ),
  })),
);

function fmtVal(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return String(Number(v.toPrecision(6)));
}
</script>

<template>
  <AppModal :open="open" width="980px" :title="title || '变量曲线'" eyebrow="测试项曲线" @close="emit('close')">
    <div class="icm-root">
    <p v-if="note" class="icm-note">{{ note }}</p>
    <p v-if="!blocks.length" class="icm-empty">没有可显示的曲线数据（检查 charts 配置里的变量是否已算出数组结果）。</p>
    <div v-if="blocks.length > 1" class="icm-tabs">
      <button
        v-for="b in blocks"
        :key="b.ci"
        type="button"
        class="icm-tab"
        :class="{ active: activeTab === b.ci }"
        @click="activeTab = b.ci"
      >{{ b.raw.title }}</button>
    </div>
    <section v-for="b in visibleBlocks" :key="b.ci" class="icm-block">
      <div class="icm-head">
        <h4>{{ b.raw.title }}</h4>
        <span v-if="b.raw.y_unit" class="icm-unit">单位：{{ b.raw.y_unit }}</span>
      </div>
      <div class="icm-legend">
        <button
          v-for="s in b.raw.series"
          :key="s.name"
          type="button"
          class="icm-chip"
          :class="{ off: hiddenKeys.has(seriesKey(b.ci, s.name)) }"
          @click="toggleSeries(b.ci, s.name)"
        >
          <i :style="{ background: s.color }" />{{ s.name }}
        </button>
      </div>
      <GenericLineChart
        :series="b.visibleSeries"
        :labels="b.raw.x_labels"
        :ref-lines="b.raw.ref_lines"
        :unit="b.raw.y_unit"
        :height="310"
      />
      <details class="icm-table-wrap">
        <summary>查看逐点数值表（{{ b.maxLen }} 个点<template v-if="b.maxLen > MAX_TABLE_ROWS">，表格仅显示前 {{ MAX_TABLE_ROWS }} 个</template>）</summary>
        <div class="table-wrap">
          <table class="data-table icm-table">
            <thead>
              <tr><th>#</th><th>横轴点 / 位置</th><th v-for="s in b.raw.series" :key="s.name">{{ s.name }}</th></tr>
            </thead>
            <tbody>
              <tr v-for="idx in Math.min(b.maxLen, MAX_TABLE_ROWS)" :key="idx">
                <td class="num">{{ idx }}</td>
                <td class="mono">{{ b.raw.x_labels?.[idx - 1] ?? idx }}</td>
                <td v-for="s in b.raw.series" :key="s.name" class="mono">{{ fmtVal(s.points?.[idx - 1]) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </details>
    </section>
    </div>
    <template #footer>
      <button type="button" class="btn btn-secondary" @click="emit('close')">关闭</button>
    </template>
  </AppModal>
</template>

<style scoped>
.icm-root { background: var(--surface-2, #171a1f); color: var(--text, #f1efe9); margin: -16px -18px; padding: 14px 18px; }
.icm-note { margin: 0 0 10px; font-size: 12px; color: var(--text-3, #a5a29a); }
.icm-empty { padding: 20px; text-align: center; color: var(--text-3, #a5a29a); }
.icm-tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
.icm-tab { padding: 6px 12px; border: 1px solid var(--border-strong, #363c46); border-radius: 6px; background: var(--surface, #121418); color: var(--text-2, #c8c5bc); font-size: 12px; cursor: pointer; }
.icm-tab.active { background: var(--primary-soft, rgba(245,185,75,.14)); color: var(--primary-strong, #ffd27a); border-color: var(--primary-border, rgba(245,185,75,.4)); font-weight: 600; }
.icm-block { padding: 12px 14px; border: 1px solid var(--border, #262a31); border-radius: 8px; margin-bottom: 0; background: var(--surface, #121418); color: var(--text, #f1efe9); }
.icm-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }
.icm-head h4 { margin: 0; font-size: 14px; color: var(--text, #f1efe9); }
.icm-unit { font-size: 12px; color: var(--text-3, #a5a29a); font-family: var(--mono); }
.icm-legend { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 8px; }
.icm-chip {
  display: inline-flex; align-items: center; gap: 6px; padding: 3px 9px; border-radius: 14px;
  border: 1px solid var(--border, #262a31); background: var(--surface-2, #171a1f); color: var(--text-2, #c8c5bc); font-size: 12px; cursor: pointer;
}
.icm-chip i { width: 10px; height: 3px; border-radius: 2px; }
.icm-chip.off { opacity: 0.42; }
.icm-table-wrap { margin-top: 8px; }
.icm-table-wrap summary { cursor: pointer; font-size: 12px; color: var(--text-3); }
.icm-table-wrap .table-wrap { margin-top: 6px; max-height: 240px; overflow: auto; }
.icm-table td, .icm-table th { font-size: 11.5px; padding: 4px 8px; }
</style>
