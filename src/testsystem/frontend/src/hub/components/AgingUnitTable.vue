<script setup lang="ts">
/** 老化统计里“按产品 / 按工站”共用的小表：台数、结果、良率、轮次与时长。 */
import { fmtInt, fmtNum, fmtPct } from "../format";
import type { AgingUnitRow } from "../types";

type Row = AgingUnitRow & Record<string, string | number | null>;

const props = withDefaults(defineProps<{
  rows: Row[];
  /** 名称取哪个字段 */
  nameKey: string;
  /** 云端“全部站点”时显示站点列 */
  site?: boolean;
  empty?: string;
}>(), { site: false, empty: "没有数据" });

const nameOf = (row: Row) => String(row[props.nameKey] || "");
</script>

<template>
  <div v-if="rows.length" class="table-wrap">
    <table class="data-table">
      <thead><tr>
        <th v-if="site">站点</th><th>名称</th><th class="num">台数</th><th class="num">通过</th><th class="num">失败</th><th class="num">中止</th>
        <th class="num">台数良率</th><th class="num">轮次</th><th class="num">轮次失败率</th><th class="num">时长</th>
      </tr></thead>
      <tbody>
        <tr v-for="row in rows" :key="`${row.site}-${nameOf(row)}`">
          <td v-if="site">{{ row.site }}</td>
          <td>{{ nameOf(row) || "（未填）" }}</td>
          <td class="num">{{ fmtInt(row.units) }}</td>
          <td class="num">{{ fmtInt(row.pass) }}</td>
          <td class="num" :class="{ 'text-fail': row.fail > 0 }">{{ fmtInt(row.fail) }}</td>
          <td class="num">{{ fmtInt(row.stopped) }}</td>
          <td class="num">{{ fmtPct(row.pass_rate) }}</td>
          <td class="num">{{ fmtInt(row.cycles) }}</td>
          <td class="num">{{ fmtPct(row.cycle_fail_rate) }}</td>
          <td class="num">{{ fmtNum(row.hours, 1) }} h</td>
        </tr>
      </tbody>
    </table>
  </div>
  <div v-else class="panel-state state-empty"><b>{{ empty }}</b></div>
</template>
