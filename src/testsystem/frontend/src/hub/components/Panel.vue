<script setup lang="ts">
/**
 * 数据面板：细线描边 + 四角括号，带加载 / 出错 / 没有数据三种状态。
 *
 * - ``loading``：还没有拿到过数据，显示骨架条；
 * - ``error``：这次刷新失败。没有旧数据时整块显示原因和“重试”；有旧数据（``keepContent``）时内容照旧显示，
 *   底部压一条“刷新失败”的提示——服务重启那几秒页面不会整屏闪成错误态；
 * - ``empty``：请求成功但没有内容时的提示。
 */
import { computed } from "vue";

const props = withDefaults(defineProps<{
  title?: string;
  eyebrow?: string;
  loading?: boolean;
  error?: string;
  empty?: string;
  /** 内容区不留内边距（表格、拓扑铺满面板） */
  pad?: boolean;
  /** 调用方自己画标题栏 */
  head?: boolean;
  /** 出错时保留上一次的内容 */
  keepContent?: boolean;
  /** 有请求在路上：内容压暗并扫过一道光 */
  busy?: boolean;
  /** 面板高度：填满父网格的行（图表要按容器量高度） */
  fill?: boolean;
}>(), { title: "", eyebrow: "", loading: false, error: "", empty: "", pad: true, head: true, keepContent: false, busy: false, fill: false });

const emit = defineEmits<{ retry: [] }>();
const failed = computed(() => Boolean(props.error));
const showContent = computed(() => !props.loading && (!failed.value || props.keepContent));
const showEmpty = computed(() => showContent.value && !failed.value && Boolean(props.empty));
</script>

<template>
  <section class="panel" :class="{ 'no-pad': !pad, 'is-busy': busy && showContent, fill }">
    <i class="corner tl" /><i class="corner tr" /><i class="corner bl" /><i class="corner br" />
    <header v-if="head" class="panel-head">
      <div class="panel-title">
        <span v-if="eyebrow" class="panel-eyebrow">{{ eyebrow }}</span>
        <h3 v-if="title">{{ title }}</h3>
        <slot name="title" />
      </div>
      <div class="panel-tools"><slot name="tools" /></div>
    </header>
    <div class="panel-body">
      <template v-if="showContent">
        <slot />
        <div v-if="showEmpty" class="panel-state state-empty"><b>{{ empty }}</b><slot name="empty-hint" /></div>
      </template>
      <div v-else-if="loading" class="panel-state" aria-busy="true">
        <span class="skeleton-line w60" /><span class="skeleton-line w80" /><span class="skeleton-line w40" />
      </div>
      <div v-else class="panel-state state-error">
        <span :title="error">{{ error }}</span>
        <button class="btn btn-small" type="button" @click="emit('retry')">重试</button>
      </div>
    </div>
    <div v-if="failed && showContent" class="panel-strip" :title="error">刷新失败：{{ error }}（显示的是上一次的数据）</div>
  </section>
</template>

<style scoped>
.panel-title { min-width: 0; }
.panel.fill { height: 100%; }
/* 出错但保留旧数据：底部压一条提示，不挡内容 */
.panel-strip {
  flex: none;
  padding: 5px 14px;
  border-top: 1px solid color-mix(in srgb, var(--fail) 35%, transparent);
  background: rgba(251, 113, 133, .08);
  color: var(--fail);
  font-size: 11.5px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
