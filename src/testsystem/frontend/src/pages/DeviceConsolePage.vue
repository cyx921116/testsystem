<script setup lang="ts">
/**
 * 设备操控：手动控制 / 设备诊断 / 机器配置 三合一。
 *
 * - 三个标签共享同一台设备的同一连接（carveraConnection store），页内切换标签不断开；
 * - 手动控制与设备诊断两个组件保持挂载（v-show），各自的表单状态与轮询不因切标签而重置；
 * - 离开本页面时由连接 store 的路由守卫释放连接（与合并前行为一致）；
 * - /manual 与 /diagnostics 旧路径重定向到 /device?tab=…，老书签不断链。
 */
import { onMounted, ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import ManualPage from "./ManualPage.vue";
import DiagnosticsPage from "./DiagnosticsPage.vue";
import MachineConfigTab from "../components/MachineConfigTab.vue";
import { bootstrap } from "../stores/carveraConnection";

const TABS = [
  { key: "manual", label: "手动控制" },
  { key: "diagnostics", label: "设备诊断" },
  { key: "config", label: "机器配置" },
] as const;
type TabKey = (typeof TABS)[number]["key"];

const route = useRoute();
const router = useRouter();
const validTab = (value: unknown): value is TabKey => TABS.some((item) => item.key === value);
const tab = ref<TabKey>(validTab(route.query.tab) ? route.query.tab : "manual");

function switchTab(key: TabKey) {
  tab.value = key;
  router.replace({ query: { ...route.query, tab: key } });
}

onMounted(() => void bootstrap());
</script>

<template>
  <div class="device-console">
    <div class="console-tabs">
      <button
        v-for="item in TABS"
        :key="item.key"
        type="button"
        class="console-tab"
        :class="{ active: tab === item.key }"
        @click="switchTab(item.key)"
      >{{ item.label }}</button>
    </div>
    <div v-show="tab === 'manual'" class="console-pane"><ManualPage /></div>
    <div v-show="tab === 'diagnostics'" class="console-pane"><DiagnosticsPage /></div>
    <div v-show="tab === 'config'" class="console-pane config-pane"><MachineConfigTab /></div>
  </div>
</template>

<style scoped>
.device-console { display: flex; flex-direction: column; gap: 10px; min-height: 0; height: 100%; }
.console-tabs { display: flex; flex-wrap: wrap; border: 1px solid var(--border-strong); border-radius: 8px; overflow: hidden; width: fit-content; max-width: 100%; background: var(--surface); }
.console-tab { flex: 1 1 auto; padding: 7px 18px; border: none; background: transparent; color: var(--text-2); font-size: 12.5px; white-space: nowrap; cursor: pointer; }
.console-tab + .console-tab { border-left: 1px solid var(--border); }
.console-tab.active { background: var(--primary-soft); color: var(--primary-strong); font-weight: 700; }
.console-pane { min-height: 0; }
/* 机器配置是长列表：面板内自滚动，不撑破整页 */
.config-pane { overflow-y: auto; }
</style>
