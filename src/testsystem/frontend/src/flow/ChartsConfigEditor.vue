<script setup lang="ts">
/** 测试节点通用曲线（charts）配置表单：填变量名/数组引用即可在测试项旁显示曲线图标并弹窗画折线图。 */
import { reactive, watch } from "vue";
import type { ItemChartSeriesConfig, ItemChartSpec } from "../lib/itemCharts";

const props = defineProps<{ charts?: ItemChartSpec[] }>();
const emit = defineEmits<{ change: [charts: ItemChartSpec[] | undefined] }>();

const palette = ["#ef4444", "#3b82f6", "#22c55e", "#d946ef", "#eab308", "#14b8a6"];

function list(): ItemChartSpec[] {
  return (props.charts || []).map((c) => ({
    ...c,
    series: (c.series || []).map((s) => (typeof s === "string" ? { name: s, values: s } : { ...s })),
    ref_lines: [...(c.ref_lines || [])],
  }));
}

function commit(next: ItemChartSpec[]) {
  emit("change", next.length ? next : undefined);
}

function addChart() {
  const next = list();
  next.push({
    title: `曲线 ${next.length + 1}`,
    y_unit: "mm",
    auto_open: false,
    series: [{ name: "曲线1", values: "", color: palette[0] }],
  });
  commit(next);
}

function updateChart(index: number, patch: Partial<ItemChartSpec>) {
  const next = list();
  next[index] = { ...next[index], ...patch };
  commit(next);
}

function removeChart(index: number) {
  resetRefDrafts();
  commit(list().filter((_, i) => i !== index));
}

function addSeries(index: number) {
  const next = list();
  const c = next[index];
  const series = [...(c.series || []), { name: "", values: "", color: palette[(c.series?.length || 0) % palette.length] }];
  c.series = series;
  commit(next);
}

function updateSeries(ci: number, si: number, patch: Partial<ItemChartSeriesConfig>) {
  const next = list();
  const series = ((next[ci].series || []).map((s) => (typeof s === "string" ? { name: s, values: s } : s))).slice();
  series[si] = { ...series[si], ...patch };
  next[ci].series = series;
  commit(next);
}

function removeSeries(ci: number, si: number) {
  const next = list();
  next[ci].series = (next[ci].series || []).filter((_, i) => i !== si);
  commit(next);
}

function refLinesText(c: ItemChartSpec): string {
  return (c.ref_lines || [])
    .map((l) => (typeof l === "number" ? String(l) : l && typeof l === "object" ? String((l as { value?: unknown }).value ?? "") : ""))
    .filter(Boolean)
    .join(", ");
}

interface RefLineDraft {
  text: string;
  focused: boolean;
  emittedText: string;
}

const refDrafts = reactive<Record<number, RefLineDraft>>({});

function resetRefDrafts() {
  for (const key of Object.keys(refDrafts)) delete refDrafts[Number(key)];
}

function draftFor(ci: number): RefLineDraft {
  const fallbackText = refLinesText(props.charts?.[ci] || {});
  if (!refDrafts[ci]) refDrafts[ci] = { text: fallbackText, focused: false, emittedText: fallbackText };
  return refDrafts[ci];
}

function parseRefLines(text: string): number[] {
  return text.split(/[,，]/).map((p) => p.trim()).filter(Boolean)
    .map(Number).filter((n) => Number.isFinite(n));
}

watch(() => (props.charts || []).map((c) => JSON.stringify(c.ref_lines || [])), (nextList) => {
  nextList.forEach((_, ci) => {
    const externalText = refLinesText(props.charts?.[ci] || {});
    const draft = refDrafts[ci];
    if (!draft) refDrafts[ci] = { text: externalText, focused: false, emittedText: externalText };
    else if (!draft.focused || externalText !== draft.emittedText) {
      draft.text = externalText;
      draft.emittedText = externalText;
    }
  });
  for (const key of Object.keys(refDrafts)) if (Number(key) >= nextList.length) delete refDrafts[Number(key)];
}, { immediate: true });

function onRefLinesFocus(ci: number) {
  draftFor(ci).focused = true;
}

function onRefLinesInput(ci: number, event: Event) {
  const draft = draftFor(ci);
  draft.text = (event.target as HTMLInputElement).value;
  const lines = parseRefLines(draft.text);
  draft.emittedText = lines.join(", ");
  updateChart(ci, { ref_lines: lines });
}

function onRefLinesBlur(ci: number) {
  const draft = draftFor(ci);
  draft.focused = false;
  const externalText = refLinesText(props.charts?.[ci] || {});
  draft.text = externalText;
  draft.emittedText = externalText;
}

function setXLabels(ci: number, raw: string) {
  const text = raw.trim();
  updateChart(ci, { x_labels: text === "" ? undefined : text });
}
</script>

<template>
  <div class="pilot-inspector-section charts-cfg-section">
    <div class="pilot-section-title"><strong>曲线图表（可选）</strong><span>配变量出曲线弹窗</span></div>
    <p class="pilot-inspector-note">
      与老化监控变量类似：每条曲线填数组变量（如 <code>${b1_err}</code> 或直接写变量名 <code>b1_err</code>），元素按顺序画成折线。
      测试项结束（含失败）后自动生成曲线；勾选「自动弹窗」时测试项跑完会自动弹出折线图。
    </p>
    <div v-for="(c, ci) in charts || []" :key="ci" class="cc-card">
      <div class="cc-card-head">
        <input :value="c.title || ''" placeholder="曲线标题（如 X 轴补偿前后误差对比）" @input="updateChart(ci, { title: ($event.target as HTMLInputElement).value })" />
        <button type="button" class="cc-del" title="删除这组曲线" @click="removeChart(ci)">×</button>
      </div>
      <div class="cc-grid">
        <label class="cc-field"><span>纵轴单位</span><input :value="c.y_unit || ''" placeholder="如 mm / μm" @input="updateChart(ci, { y_unit: ($event.target as HTMLInputElement).value })" /></label>
        <label class="cc-field"><span>横轴标签变量</span><input :value="typeof c.x_labels === 'string' ? c.x_labels : ''" placeholder="可空，如 ${pos_labels}" @input="setXLabels(ci, ($event.target as HTMLInputElement).value)" /></label>
        <label class="cc-field"><span>参考线数值（逗号分隔）</span><input :value="draftFor(ci).text" placeholder="如 0.02, -0.02（公差线）" @focus="onRefLinesFocus(ci)" @input="onRefLinesInput(ci, $event)" @blur="onRefLinesBlur(ci)" /></label>
        <label class="cc-check">
          <input type="checkbox" :checked="c.auto_open === true" @change="updateChart(ci, { auto_open: ($event.target as HTMLInputElement).checked })" />
          <span>本项跑完自动弹出曲线</span>
        </label>
      </div>
      <div class="cc-series-head"><span>曲线序列（变量名 / ${变量}）</span><button type="button" class="text-button" @click="addSeries(ci)">＋ 加一条曲线</button></div>
      <div v-for="(s, si) in (c.series || [])" :key="si" class="cc-series-row">
        <input type="color" class="cc-color" :value="(typeof s === 'string' ? palette[si % palette.length] : s.color) || palette[si % palette.length]" title="曲线颜色" @input="updateSeries(ci, si, { color: ($event.target as HTMLInputElement).value })" />
        <input :value="typeof s === 'string' ? s : s.name || ''" placeholder="曲线名（如 补偿前第1次）" class="cc-s-name" @input="updateSeries(ci, si, { name: ($event.target as HTMLInputElement).value })" />
        <input :value="typeof s === 'string' ? s : String(s.values ?? '')" placeholder="数组变量（如 ${b1_err}）" class="cc-s-val mono" @input="updateSeries(ci, si, { values: ($event.target as HTMLInputElement).value })" />
        <button type="button" class="cc-del" title="删除该曲线" @click="removeSeries(ci, si)">×</button>
      </div>
    </div>
    <button type="button" class="btn btn-secondary btn-small cc-add-btn" @click="addChart">＋ 添加曲线图表</button>
  </div>
</template>

<style scoped>
.charts-cfg-section { margin-top: 8px; color: var(--text, #f1efe9); min-width: 0; max-width: 100%; }
.charts-cfg-section input:not([type="checkbox"]):not([type="color"]) {
  background: var(--surface-3, #1f232a);
  color: var(--text, #f1efe9);
  border: 1px solid var(--border-strong, #363c46);
  border-radius: 6px;
  padding: 5px 8px;
  min-height: 30px;
  max-width: 100%;
  min-width: 0;
  font-size: 12px;
  line-height: 1.4;
  box-sizing: border-box;
}
.charts-cfg-section input:not([type="checkbox"]):not([type="color"]):focus {
  outline: none;
  border-color: var(--primary, #f5b94b);
  background: var(--surface-2, #171a1f);
}
.charts-cfg-section input::placeholder { color: var(--text-3, #8c8981); }
.charts-cfg-section input[type="checkbox"] { accent-color: var(--primary, #f5b94b); flex: none; }
.cc-card { border: 1px solid var(--border); border-radius: 6px; padding: 8px; margin-bottom: 8px; background: var(--surface-2); display: grid; grid-template-columns: minmax(0, 1fr); gap: 7px; min-width: 0; max-width: 100%; box-sizing: border-box; }
.cc-card-head { display: flex; gap: 6px; min-width: 0; }
.cc-card-head input { flex: 1 1 0; width: 100%; font-weight: 600; }
/* auto-fit：容器够宽才两列，窄侧栏（300px 检查器）自动收成一列，不再被 input 固有宽度撑破 */
.cc-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 6px; font-size: 11.5px; min-width: 0; }
.cc-field { display: grid; gap: 2px; color: var(--text-3); min-width: 0; }
.cc-field input { width: 100%; max-width: 100%; min-width: 0; box-sizing: border-box; }
.cc-check { display: flex; align-items: center; flex-wrap: wrap; gap: 5px; color: var(--text-2); font-size: 11px; line-height: 1.4; min-width: 0; }
.cc-series-head { display: flex; flex-wrap: wrap; gap: 4px 8px; justify-content: space-between; align-items: center; font-size: 11px; color: var(--text-3); min-width: 0; }
.cc-series-row { display: flex; align-items: center; gap: 4px; min-width: 0; max-width: 100%; }
.cc-s-name { flex: 2 1 0; min-width: 0; width: 100%; }
.cc-s-val { flex: 3 1 0; min-width: 0; width: 100%; }
.cc-color { flex: 0 0 22px; width: 22px; height: 26px; padding: 0; border: 1px solid var(--border); border-radius: 4px; background: none; cursor: pointer; box-sizing: border-box; }
.cc-del { flex: none; border: 1px solid var(--border); background: transparent; color: var(--text-3); border-radius: 4px; cursor: pointer; padding: 0 7px; }
.cc-del:hover { color: #ef4444; border-color: #ef4444; }
.cc-add-btn { width: 100%; }
</style>
