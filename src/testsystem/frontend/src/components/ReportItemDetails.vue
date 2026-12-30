<script setup lang="ts">
/** 报告测试项明细：指标摘要分行展示、逐点/提示打印折叠分组、断言按判据聚合成紧凑表格。 */
import { computed } from "vue";
import { buildReportPrintBlocks, groupItemAssertions } from "../lib/reportItemView";

const props = defineProps<{
  item: { prints?: unknown[]; assertions?: unknown[]; attempts?: number };
}>();

const blocks = computed(() => buildReportPrintBlocks(
  (props.item.prints || []) as Array<{ label?: unknown; value?: unknown; attempt?: unknown }>,
  props.item.attempts || 1,
));
const summaryBlocks = computed(() => blocks.value.filter((b) => b.kind === "summary"));
const normalBlocks = computed(() => blocks.value.filter((b) => b.kind === "normal"));
const foldBlocks = computed(() => blocks.value.filter((b) => b.kind === "points" || b.kind === "prompt"));
const assertGroups = computed(() => groupItemAssertions(props.item.assertions));
const assertTotal = computed(() => (props.item.assertions || []).length);
</script>

<template>
  <div class="rid-root">
    <div v-for="b in summaryBlocks" :key="b.key" class="rid-summary">
      <b class="rid-summary-title">{{ b.title }}</b>
      <div v-for="(line, i) in b.lines" :key="i" class="rid-summary-line">{{ line }}</div>
    </div>
    <div v-for="b in normalBlocks" :key="b.key" class="rid-normal">{{ b.lines[0] }}</div>
    <details v-for="b in foldBlocks" :key="b.key" class="rid-fold" :class="{ 'rid-prompt': b.kind === 'prompt' }">
      <summary class="rid-toggle">{{ b.title }}</summary>
      <div class="rid-fold-body">
        <div v-for="(line, i) in b.lines" :key="i">{{ line }}</div>
      </div>
    </details>
    <details v-if="assertGroups.length" class="rid-fold">
      <summary class="rid-toggle">断言明细（{{ assertTotal }} 条，合并为 {{ assertGroups.length }} 组）</summary>
      <div class="rid-assert-wrap">
        <table class="rid-assert-table">
          <thead><tr><th>检查项</th><th>判据</th><th>实测</th><th>结果</th></tr></thead>
          <tbody>
            <tr v-for="g in assertGroups" :key="g.key">
              <td>
                <div class="rid-a-label">{{ g.label }}</div>
                <div v-if="g.expr && g.expr !== g.label" class="rid-a-expr">{{ g.expr }}</div>
              </td>
              <td class="mono">{{ g.criterion }}</td>
              <td class="mono">{{ g.actualRange }}</td>
              <td class="rid-a-status">
                <span class="rid-a-badge" :class="g.allPassed ? 'ok' : 'bad'">{{ g.allPassed ? "PASS" : "FAIL" }}</span>
                <span v-if="g.count > 1" class="rid-a-count">{{ g.passedCount }}/{{ g.count }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </details>
  </div>
</template>

<style scoped>
.rid-root { display: flex; flex-direction: column; gap: 5px; margin-top: 6px; }
.rid-summary {
  padding: 6px 8px;
  border-radius: 6px;
  background: rgba(20, 184, 166, .08);
  border: 1px solid rgba(20, 184, 166, .22);
  color: var(--text-2, #cbd5e1);
  font-size: 11.5px;
  line-height: 1.55;
  word-break: break-word;
}
.rid-summary-title { display: block; margin-bottom: 2px; color: #0d9488; font-size: 11.5px; }
.rid-summary-line { padding-left: 8px; position: relative; }
.rid-summary-line::before { content: "·"; position: absolute; left: 0; color: #14b8a6; }
.rid-normal { font-size: 11.5px; color: var(--text-2, #94a3b8); line-height: 1.5; word-break: break-word; }
.rid-fold { font-size: 11.5px; }
.rid-toggle { cursor: pointer; color: var(--primary, #38bdf8); user-select: none; list-style-position: inside; }
.rid-prompt .rid-toggle { color: var(--text-3, #94a3b8); }
.rid-fold-body {
  max-height: 220px;
  overflow: auto;
  margin-top: 4px;
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--surface-3, rgba(15, 23, 42, .5));
  font: 11px/1.6 var(--font-mono, monospace);
  color: var(--text-2, #cbd5e1);
  word-break: break-word;
}
.rid-assert-wrap { margin-top: 4px; max-height: 280px; overflow: auto; border: 1px solid var(--border, #334155); border-radius: 6px; }
.rid-assert-table { width: 100%; border-collapse: collapse; font-size: 11px; }
.rid-assert-table th {
  position: sticky;
  top: 0;
  background: var(--surface-2, #1e293b);
  color: var(--text-3, #94a3b8);
  font-weight: 600;
  text-align: left;
  padding: 5px 6px;
  border-bottom: 1px solid var(--border, #334155);
}
.rid-assert-table td { padding: 5px 6px; border-bottom: 1px solid var(--border, #334155); vertical-align: top; color: var(--text-2, #cbd5e1); }
.rid-assert-table tr:last-child td { border-bottom: none; }
.mono { font-family: var(--font-mono, monospace); white-space: nowrap; }
.rid-a-label { line-height: 1.4; word-break: break-word; }
.rid-a-expr { color: var(--text-3, #94a3b8); font: 10.5px var(--font-mono, monospace); margin-top: 1px; }
.rid-a-status { white-space: nowrap; }
.rid-a-badge { font-weight: 700; font-size: 10.5px; }
.rid-a-badge.ok { color: var(--pass, #22c55e); }
.rid-a-badge.bad { color: var(--fail, #ef4444); }
.rid-a-count { margin-left: 4px; color: var(--text-3, #94a3b8); font-size: 10.5px; }
</style>
