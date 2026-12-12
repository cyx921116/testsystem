<script setup lang="ts">
/**
 * 统计筛选条：时间范围胶囊（今日 / 近 24 小时 / 近 7 天 / 近 30 天）+ 产品、工站下拉。
 * 各统计页共用，保证口径与操作一致。
 */
import type { RangeKey } from "../types";

withDefaults(defineProps<{
  range: RangeKey;
  product: string;
  station: string;
  products: { code: string; name: string }[];
  stations: { code: string; name: string }[];
  /** 不提供工站筛选的页面（操作日志） */
  showStation?: boolean;
  /** 不提供产品筛选的页面 */
  showProduct?: boolean;
}>(), { showStation: true, showProduct: true });

const emit = defineEmits<{ "update:range": [value: RangeKey]; "update:product": [value: string]; "update:station": [value: string] }>();

const ranges: { key: RangeKey; label: string }[] = [
  { key: "today", label: "今日" },
  { key: "24h", label: "近 24 小时" },
  { key: "7d", label: "近 7 天" },
  { key: "30d", label: "近 30 天" },
];
</script>

<template>
  <div class="toolbar-actions">
    <div class="seg" role="group" aria-label="时间范围">
      <button
        v-for="item in ranges"
        :key="item.key"
        type="button"
        :class="{ active: range === item.key }"
        @click="emit('update:range', item.key)"
      >{{ item.label }}</button>
    </div>
    <select v-if="showProduct" class="input" aria-label="产品" :value="product" @change="emit('update:product', ($event.target as HTMLSelectElement).value)">
      <option value="">全部产品</option>
      <option v-for="item in products" :key="item.code" :value="item.code">{{ item.name ? `${item.code} · ${item.name}` : item.code }}</option>
    </select>
    <select v-if="showStation" class="input" aria-label="工站" :value="station" @change="emit('update:station', ($event.target as HTMLSelectElement).value)">
      <option value="">全部工站</option>
      <option v-for="item in stations" :key="item.code" :value="item.code">{{ item.name ? `${item.code} · ${item.name}` : item.code }}</option>
    </select>
  </div>
</template>
