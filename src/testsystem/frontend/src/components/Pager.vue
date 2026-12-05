<script setup lang="ts">
/** 分页器：区间文字 + 上一页/下一页；页码从 0 开始，翻页由父页面在 change 里重新拉数据。 */
import { computed } from "vue";

const props = defineProps<{ page: number; pageSize: number; total: number }>();
const emit = defineEmits<{ change: [page: number] }>();

const rangeText = computed(() => {
  if (!props.total) return "没有记录";
  const start = props.page * props.pageSize + 1;
  const end = Math.min(props.total, (props.page + 1) * props.pageSize);
  return `第 ${start}–${end} 条，共 ${props.total} 条`;
});
const hasNext = computed(() => (props.page + 1) * props.pageSize < props.total);
</script>

<template>
  <div class="pager">
    <span class="info">{{ rangeText }}</span>
    <button class="btn btn-small btn-secondary" :disabled="page <= 0" @click="emit('change', page - 1)">上一页</button>
    <button class="btn btn-small btn-secondary" :disabled="!hasNext" @click="emit('change', page + 1)">下一页</button>
  </div>
</template>
