<script setup lang="ts">
/** 面板页头的“最近刷新”说明：有数据时是时刻，出错时标黄并悬停看原因。 */
import { computed } from "vue";
import { fmtStamp } from "../format";

const props = withDefaults(defineProps<{
  updatedAt: number;
  error?: string;
  /** 自动刷新间隔（秒），0 表示不自动刷新 */
  interval?: number;
  paused?: boolean;
}>(), { error: "", interval: 0, paused: false });

const text = computed(() => (props.error ? "刷新失败" : fmtStamp(props.updatedAt)));
const title = computed(() => props.error || (props.interval ? `每 ${props.interval} 秒自动刷新` : ""));
</script>

<template>
  <span class="stamp" :class="{ stale: !!error }" :title="title">
    <i />{{ text }}<template v-if="!error && interval && updatedAt && !paused"> · 每 {{ interval }} 秒刷新</template><template v-if="paused && !error"> · 已暂停</template>
  </span>
</template>
