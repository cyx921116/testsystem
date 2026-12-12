<script setup lang="ts">
/**
 * 通用记录表：追溯页的扫码、烧录、老化、调试等明细字段随数据来源变化，这里按字段名出列。
 * ``columns`` 给了就按它出（列名 + 显示方式），没给就取第一条记录里适合显示的简单字段。
 */
import { computed } from "vue";
import { clip, fmtMs, fmtTime } from "../format";

export interface RecordColumn {
  key: string;
  label: string;
  kind?: "text" | "time" | "ms" | "badge" | "json";
  /** 值的显示文字（状态代码翻译成中文等）；不给就原样显示 */
  format?: (value: unknown) => string;
}

const props = withDefaults(defineProps<{
  rows: Record<string, unknown>[];
  columns?: RecordColumn[];
  empty?: string;
}>(), { columns: () => [], empty: "没有记录" });

const HIDDEN = new Set(["site", "sn", "run_id"]);
const MAX_AUTO_COLUMNS = 10;

const shown = computed<RecordColumn[]>(() => {
  if (props.columns.length) return props.columns;
  const columns: RecordColumn[] = [];
  for (const [key, value] of Object.entries(props.rows[0] ?? {})) {
    if (HIDDEN.has(key)) continue;
    columns.push({ key, label: key, kind: typeof value === "object" && value !== null ? "json" : "text" });
    if (columns.length >= MAX_AUTO_COLUMNS) break;
  }
  return columns;
});

function text(row: Record<string, unknown>, column: RecordColumn): string {
  const value = row[column.key];
  if (value === null || value === undefined || value === "") return "—";
  if (column.format) return column.format(value);
  if (column.kind === "time") return fmtTime(String(value));
  if (column.kind === "ms") return typeof value === "number" ? fmtMs(value) : String(value);
  if (column.kind === "json") return clip(typeof value === "string" ? value : JSON.stringify(value), 80);
  if (typeof value === "object") return clip(JSON.stringify(value), 80);
  if (typeof value === "boolean") return value ? "是" : "否";
  return String(value);
}

/** 时间列按字段名认：没指定 kind 但名字像时间的也按时间显示 */
function isTime(column: RecordColumn): boolean {
  return column.kind === "time" || (!column.kind && /(^|_)(at|time)$/.test(column.key));
}

function statusOf(row: Record<string, unknown>, column: RecordColumn): { label: string; tone: string } {
  const value = String(row[column.key] ?? "");
  const upper = value.toUpperCase();
  const tone = ["PASS", "OK", "SUCCESS", "FIXED", "ALLOWED", "DONE", "COMPLETED"].includes(upper) ? "badge-pass"
    : ["FAIL", "FAILED", "ERROR", "SCRAP", "BLOCKED", "DENIED"].includes(upper) ? "badge-fail"
      : ["RUNNING", "UPLOADING"].includes(upper) ? "badge-running"
        : ["PENDING", "QUEUED", "IDLE"].includes(upper) ? "badge-pending" : "badge-warning";
  return { label: (column.format ? column.format(value) : value) || "—", tone };
}
</script>

<template>
  <div v-if="rows.length" class="table-wrap">
    <table class="data-table">
      <thead>
        <tr><th v-for="column in shown" :key="column.key" :class="{ num: column.kind === 'ms' }">{{ column.label }}</th></tr>
      </thead>
      <tbody>
        <tr v-for="(row, index) in rows" :key="index">
          <td v-for="column in shown" :key="column.key" :class="{ num: column.kind === 'ms', mono: isTime(column) }" :title="column.kind === 'json' ? text(row, column) : undefined">
            <span v-if="column.kind === 'badge'" class="badge" :class="statusOf(row, column).tone">{{ statusOf(row, column).label }}</span>
            <template v-else>{{ isTime(column) ? text(row, { ...column, kind: "time" }) : text(row, column) }}</template>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
  <div v-else class="panel-empty">{{ empty }}</div>
</template>
