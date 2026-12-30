<script setup lang="ts">
/**
 * 设备操控：手动控制 / 设备诊断 / 机器配置 三合一。
 *
 * - 三个标签共享同一台设备的同一连接（carveraConnection store），页内切换标签不断开；
 * - 手动控制与设备诊断两个组件保持挂载（v-show），各自的表单状态与轮询不因切标签而重置；
 * - 离开本页面时由连接 store 的路由守卫释放连接（与合并前行为一致）；
 * - /manual 与 /diagnostics 旧路径重定向到 /device?tab=…，老书签不断链。
 */
import { computed, onMounted } from "vue";
import { useRoute, useRouter } from "vue-router";
import ManualPage from "./ManualPage.vue";
import DiagnosticsPage from "./DiagnosticsPage.vue";
import MachineConfigTab from "../components/MachineConfigTab.vue";
import { bootstrap } from "../stores/carveraConnection";

const TABS = [
  { key: "manual", label: "手动控制", glyph: "✛" },
  { key: "diagnostics", label: "设备诊断", glyph: "⌁" },
  { key: "config", label: "机器配置", glyph: "⚙" },
] as const;
type TabKey = (typeof TABS)[number]["key"];

const route = useRoute();
const router = useRouter();
const validTab = (value: unknown): value is TabKey => TABS.some((item) => item.key === value);
const tab = computed<TabKey>(() => validTab(route.query.tab) ? route.query.tab : "manual");

function switchTab(key: TabKey) {
  void router.replace({ query: { ...route.query, tab: key } });
}

onMounted(() => void bootstrap());
</script>

<template>
  <div class="device-console">
    <!-- 页头吸顶：标题在左、三个标签在右，滚动时标签始终可达；窄屏标签换行到标题下方 -->
    <div class="console-head">
      <div class="console-title">
        <span class="eyebrow">DEVICE</span>
        <h2>设备操控</h2>
        <p>同一连接三个标签切换：手动控制 / 设备诊断 / 机器配置，互切不断开</p>
      </div>
      <div class="console-tabs" role="tablist" aria-label="设备操控标签">
        <button
          v-for="item in TABS"
          :key="item.key"
          type="button"
          role="tab"
          class="console-tab"
          :class="{ active: tab === item.key }"
          :aria-selected="tab === item.key"
          @click="switchTab(item.key)"
        ><span class="ic">{{ item.glyph }}</span>{{ item.label }}</button>
      </div>
    </div>
    <div v-show="tab === 'manual'" class="console-pane"><ManualPage /></div>
    <div v-show="tab === 'diagnostics'" class="console-pane"><DiagnosticsPage /></div>
    <div v-show="tab === 'config'" class="console-pane config-pane"><MachineConfigTab /></div>
  </div>
</template>

<style scoped>
.device-console { display: flex; flex-direction: column; gap: 12px; min-height: 0; height: 100%; }
.console-head {
  position: sticky; top: 0; z-index: 25;
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px 16px;
  padding: 10px 14px; margin: -4px -4px 0;
  border: 1px solid var(--border); border-radius: var(--radius-lg);
  background: var(--surface-glass); backdrop-filter: blur(10px);
  box-shadow: var(--shadow);
}
.console-title { display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px 10px; min-width: 0; }
.console-title h2 { margin: 0; font-size: 16px; letter-spacing: .5px; }
.console-title p { margin: 0; color: var(--text-3); font-size: 11.5px; }
.console-tabs { display: inline-flex; gap: 3px; padding: 3px; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-2); }
.console-tab { display: inline-flex; align-items: center; gap: 6px; padding: 6px 16px; border: none; border-radius: 7px; background: transparent; color: var(--text-2); font-size: 12.5px; font-weight: 600; white-space: nowrap; cursor: pointer; transition: background .12s, color .12s; }
.console-tab .ic { font-size: 13px; line-height: 1; }
.console-tab.active { background: var(--surface); color: var(--primary-strong); box-shadow: 0 1px 4px rgba(0, 0, 0, .18); }
.console-pane { min-height: 0; }
/* 机器配置是长列表：面板内自滚动，不撑破整页 */
.config-pane { overflow-y: auto; }
@media (max-width: 760px) {
  .console-head { align-items: stretch; flex-direction: column; }
  .console-tabs { width: 100%; }
  .console-tab { flex: 1; justify-content: center; padding: 6px 8px; }
}
</style>
