<script setup lang="ts">
/** 烧录统计里“按固件 / 后端 / 目标 / 产品 / 工站 / 操作员”共用的分组表。 */
import { fmtInt, fmtMs, fmtPct } from "../format";
import type { FlashGroup } from "../types";

type Row = FlashGroup & Record<string, string | number | null>;

withDefaults(defineProps<{
  rows: Row[];
  /** 名称取哪个字段 */
  nameKey: string;
  nameTitle?: string;
  /** 名称后面再带一列（如固件的版本） */
  subKey?: string;
  subTitle?: string;
  /** 云端“全部站点”时显示站点列 */
  site?: boolean;
  empty?: string;
}>(), { nameTitle: "名称", subKey: "", subTitle: "", site: false, empty: "统计区间内没有数据" });

const nameOf = (row: Row, key: string) => String(row[key] || "");
</script>

<template>
  <div v-if="rows.length" class="table-wrap">
    <table class="data-table">
      <thead><tr>
        <th v-if="site">站点</th><th>{{ nameTitle }}</th><th v-if="subKey">{{ subTitle }}</th>
        <th class="num">烧录记录</th><th class="num">成功</th><th class="num">失败</th><th class="num">成功率</th><th class="num">平均耗时</th>
        <th class="num">烧录台任务</th><th class="num">成功 / 失败 / 取消</th><th class="num">任务成功率</th><th class="num">平均排队</th>
      </tr></thead>
      <tbody>
        <tr v-for="row in rows" :key="`${row.site}-${nameOf(row, nameKey)}`">
          <td v-if="site">{{ row.site }}</td>
          <td>{{ nameOf(row, nameKey) || "（未填）" }}</td>
          <td v-if="subKey" class="mono">{{ nameOf(row, subKey) || "—" }}</td>
          <td class="num">{{ fmtInt(row.records) }}</td>
          <td class="num">{{ fmtInt(row.ok) }}</td>
          <td class="num" :class="{ 'text-fail': row.fail > 0 }">{{ fmtInt(row.fail) }}</td>
          <td class="num">{{ fmtPct(row.rate) }}</td>
          <td class="num">{{ row.records ? fmtMs(row.avg_duration_ms) : "—" }}</td>
          <td class="num">{{ fmtInt(row.jobs) }}</td>
          <td class="num">{{ fmtInt(row.jobs_ok) }} / <span :class="{ 'text-fail': row.jobs_fail > 0 }">{{ fmtInt(row.jobs_fail) }}</span> / {{ fmtInt(row.jobs_cancelled) }}</td>
          <td class="num">{{ fmtPct(row.job_rate) }}</td>
          <td class="num">{{ row.jobs ? fmtMs(row.avg_queue_ms) : "—" }}</td>
        </tr>
      </tbody>
    </table>
  </div>
  <div v-else class="panel-state state-empty"><b>{{ empty }}</b></div>
</template>
