<script setup lang="ts">
/**
 * 应用骨架：登录页直接渲染路由；登录后展示「侧边栏 + 顶栏 + 内容区」工作台。
 * 负责：侧边栏分组导航与收起、实时时钟、后端健康轮询（驱动工位状态灯）、全局声音开关。
 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api, setConnectivityHandler } from "./lib/api";
import type { MasterItem } from "./lib/types";
import { roleText } from "./lib/format";
import { playTick, setSoundEnabled, sound, warmUpSound } from "./lib/sound";
import { navGroups, navItems } from "./router";
import { data, loadFirmware, loadMasterData, loadScripts } from "./stores/data";
import { modals } from "./stores/modals";
import { hasFeature, logout, session } from "./stores/session";
import CarveraDatalist from "./components/CarveraDatalist.vue";
import CommItemModal from "./components/CommItemModal.vue";
import ConfirmDialog from "./components/ConfirmDialog.vue";
import LocalFilePicker from "./components/LocalFilePicker.vue";
import NavIcon from "./components/NavIcon.vue";
import PasswordModal from "./components/PasswordModal.vue";
import ReportModal from "./components/ReportModal.vue";
import ToastHost from "./components/ToastHost.vue";

const route = useRoute();
const router = useRouter();
const now = ref(new Date().toLocaleString("zh-CN", { hour12: false }));
const serverOk = ref(true);
/** 调试模式（系统设置）：开着时同步与上报全部停用，顶部横幅常显提醒（随健康检查每 5 秒刷新） */
const debugMode = ref(false);
const version = ref("");
const collapsed = ref(localStorage.getItem("pilot.sidebar") === "collapsed");
/** 侧边栏角标：报告总数 / 烧录运行中任务数（流程数直接读共享缓存 data.scripts） */
const navCounts = ref({ reports: 0, flashRunning: 0 });
let clock = 0;
let healthPoll = 0;
let countsPoll = 0;
/** 上一次健康检查带回的主数据版本：变了说明主服务端下发了新的流程 / 产品 / 工站 / 固件 */
let masterRevision: number | null = null;
let masterRefreshBusy = false;

/**
 * 主服务端下发了新的主数据：静默刷新共享缓存（流程列表、产品 / 工站、固件仓）。
 * 各页面的下拉与列表读的就是这份缓存，刷新完自动跟着变；流程编排页正在编辑的内容是它自己的副本，不会被覆盖。
 * 返回是否全部刷新成功（没成功的话下一次健康检查会再试）。
 */
async function refreshMasterData(): Promise<boolean> {
  if (masterRefreshBusy) return false;
  masterRefreshBusy = true;
  try {
    await Promise.all([
      loadScripts(),
      loadMasterData(true),
      hasFeature("firmware") || hasFeature("flash") ? loadFirmware(true) : Promise.resolve(),
    ]);
    return true;
  } catch {
    return false;
  } finally {
    masterRefreshBusy = false;
  }
}

async function checkHealth() {
  try {
    const health = await api<{ station: string; version?: string; master_revision?: number; debug_mode?: boolean }>("/api/health");
    version.value = health.version || "";
    debugMode.value = Boolean(health.debug_mode);
    if (!data.settings) {
      data.settings = { station_id: health.station, operator: "", sn_pattern: "", max_retests: 3, auto_upload: false };
    }
    serverOk.value = true;
    const revision = Number(health.master_revision ?? 0);
    if (revision === masterRevision) return;
    // 第一次只记下版本；之后每次变化（别的电脑或主服务端控制台上改了流程、产品、工站、固件）刷新一次
    if (masterRevision === null || !session.user) {
      masterRevision = revision;
    } else if (await refreshMasterData()) {
      masterRevision = revision;
    }
  } catch {
    serverOk.value = false;
  }
}

async function onLogout() {
  await logout();
  router.push("/login");
}

/** 侧边栏角标：报告总数与烧录运行中任务数。复用现有只读接口，失败静默（角标退回 0/隐藏）。 */
async function loadNavCounts() {
  if (!session.user) return;
  const [reports, flash] = await Promise.allSettled([
    hasFeature("reports") ? api<{ total: number }>("/api/reports?limit=1") : Promise.resolve(null),
    hasFeature("flash") ? api<{ status: string }[]>("/api/flash-jobs/active") : Promise.resolve(null),
  ]);
  if (reports.status === "fulfilled" && reports.value) navCounts.value.reports = reports.value.total || 0;
  if (flash.status === "fulfilled" && flash.value) navCounts.value.flashRunning = flash.value.filter((job) => job.status === "RUNNING").length;
}

/** 导航角标：报告=总数、流程=库内流程数、烧录=运行中（>0 才显示，运行色）。 */
function navBadge(name: string): number | null {
  if (name === "reports") return navCounts.value.reports;
  if (name === "scripts") return data.scripts.length;
  if (name === "flash") return navCounts.value.flashRunning > 0 ? navCounts.value.flashRunning : null;
  return null;
}

function toggleSidebar() {
  collapsed.value = !collapsed.value;
  localStorage.setItem("pilot.sidebar", collapsed.value ? "collapsed" : "expanded");
}

function toggleSound() {
  setSoundEnabled(!sound.enabled);
  if (sound.enabled) playTick();
}

onMounted(async () => {
  clock = window.setInterval(() => { now.value = new Date().toLocaleString("zh-CN", { hour12: false }); }, 1000);
  // 任何接口请求都会刷新连通状态；周期健康检查让指示器在服务恢复后自动转绿，
  // 同时带回主数据版本——主服务端下发后最多 5 秒，页面上的流程 / 产品 / 工站 / 固件列表就跟着更新
  setConnectivityHandler((online) => { serverOk.value = online; });
  healthPoll = window.setInterval(checkHealth, 5000);
  countsPoll = window.setInterval(() => void loadNavCounts(), 10000);
  await checkHealth();
  // 浏览器只允许在用户交互之后出声：第一次点击/按键时把音频上下文预热好
  window.addEventListener("pointerdown", warmUpSound, { once: true });
  window.addEventListener("keydown", warmUpSound, { once: true });
});
onUnmounted(() => {
  window.clearInterval(clock);
  window.clearInterval(healthPoll);
  window.clearInterval(countsPoll);
  setConnectivityHandler(() => {});
  window.removeEventListener("pointerdown", warmUpSound);
  window.removeEventListener("keydown", warmUpSound);
});

const visibleNav = computed(() =>
  navItems.filter((item) => (item.adminOnly ? session.user?.role === "admin" : hasFeature(item.feature))),
);
/** 按分组组织导航；当前用户在该分组里一个页面都看不到时整组不显示 */
const groups = computed(() =>
  navGroups
    .map((group) => ({ ...group, items: visibleNav.value.filter((item) => item.group === group.key) }))
    .filter((group) => group.items.length > 0),
);
/** 顶栏工位号：这台电脑执行台记住的工位优先（多工位并行时各电脑各测各的），否则用工位策略默认工站。 */
const stationCode = computed(() => data.rememberedStation || data.settings?.station_id || "STATION-01");
/** 主服务端指派工站后，操作员临时切到别的工位干活时在顶栏标注「临时」 */
const stationIsTemporary = computed(() => {
  const settings = data.settings as Record<string, unknown> | undefined;
  return settings?.station_id_source === "hub" && !!data.rememberedStation && data.rememberedStation !== settings.station_id;
});
/** 工站全名：主数据里该工位号对应的工站名称（与生产页「测试工站」下拉的显示一致）；主数据没有这个工位号时为空，顶栏只显示工位号。 */
const stationName = computed(() => data.master.stations.find((item) => item.code === stationCode.value)?.name || "");

/** 登录后拉一次工站主数据，顶栏才能把工位号翻成全名；失败静默（顶栏退回只显示工位号），各页面挂载时也会各自刷新这份缓存。 */
async function ensureStationsLoaded() {
  if (data.master.stations.length) return;
  try {
    const stations = await api<{ items: MasterItem[]; last_sync: string | null }>("/api/mes/stations");
    data.master.stations = stations.items;
    data.master.stationsSync = stations.last_sync;
  } catch {
    /* 静默：顶栏标签不是关键数据 */
  }
}
watch(() => session.user, (user) => {
  if (user) {
    ensureStationsLoaded();
    if (hasFeature("scripts")) void loadScripts();
    void loadNavCounts();
  }
}, { immediate: true });
</script>

<template>
  <!-- 全局悬浮组件：Toast 通知、Carvera 文件下拉、本地文件选择器、报告弹窗 -->
  <ToastHost />
  <CarveraDatalist />
  <LocalFilePicker />
  <CommItemModal />
  <ConfirmDialog />
  <ReportModal @changed="data.reportsVersion += 1" />

  <!-- 公共路由（登录页）：不套工作台骨架，直接渲染 -->
  <router-view v-if="route.meta.public" />

  <!-- 工作台骨架：左侧固定导航栏 + 右侧工具条与页面内容 -->
  <div v-else-if="session.user" class="app-shell" :class="{ collapsed }">
    <aside class="sidebar">
      <!-- 品牌标识：琥珀金 P 标 + 系统名称 -->
      <div class="brand" :title="collapsed ? 'PILOT · PRODUCTION TEST OS' : ''">
        <div class="brand-mark">P</div>
        <div><strong>PILOT</strong><small>PRODUCTION TEST OS</small></div>
      </div>
      <!-- 功能导航：按“生产执行 / 工程配置 / 系统”分组，按角色与功能授权过滤 -->
      <nav class="main-nav" aria-label="主导航">
        <div v-for="group in groups" :key="group.key" class="nav-group">
          <div class="nav-group-label">{{ group.label }}</div>
          <RouterLink
            v-for="item in group.items"
            :key="item.path"
            :to="item.path"
            class="nav-item"
            :class="{ active: route.path === item.path }"
            :title="item.title"
            :aria-label="item.title"
            :aria-current="route.path === item.path ? 'page' : undefined"
          >
            <span class="ic"><NavIcon :name="item.icon" /></span>
            <span class="nav-title">{{ item.title }}</span>
            <span v-if="navBadge(item.name) !== null" class="n" :class="{ run: item.name === 'flash' }">{{ navBadge(item.name) }}</span>
          </RouterLink>
        </div>
      </nav>
      <!-- 用户会话：头像、姓名角色·工位、修改密码与退出 -->
      <div class="user-session">
        <span class="user-avatar">{{ (session.user.display_name || session.user.username || "—").slice(0, 1).toUpperCase() }}</span>
        <div class="user-session-info">
          <strong>{{ session.user.display_name || session.user.username }}</strong>
          <small>{{ roleText(session.user.role) }} · 工位 {{ stationCode }}</small>
        </div>
        <div class="user-session-actions">
          <button title="修改密码" @click="modals.passwordOpen = true">密码</button>
          <button title="退出登录" @click="onLogout">退出</button>
        </div>
      </div>
    </aside>

    <main class="main-content">
      <!-- 顶栏工具条：折叠导航、工位状态、初始密码提醒、声音开关、实时时钟、角色 -->
      <header class="topbar">
        <div class="topbar-left">
          <button
            class="btn btn-ghost btn-small sidetoggle"
            type="button"
            :title="collapsed ? '展开侧边栏' : '收起侧边栏'"
            :aria-label="collapsed ? '展开侧边栏' : '收起侧边栏'"
            @click="toggleSidebar"
          >
            <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <rect x="1.5" y="2.5" width="13" height="11" rx="2" stroke="currentColor" />
              <rect x="1.5" y="2.5" width="4.5" height="11" rx="2" fill="currentColor" :opacity="collapsed ? '.25' : '.8'" />
            </svg>
          </button>
          <span
            class="station-chip"
            :title="serverOk ? `后端服务已连接${version ? `（v${version}）` : ''}` : '后端服务连接失败：请检查服务是否在运行'"
          >
            <i :class="{ offline: !serverOk }" />
            <b>工位 {{ stationCode }}<span v-if="stationName" class="st-name"> · {{ stationName }}</span></b>
            <span v-if="stationIsTemporary" class="st-temp" title="本机临时切换的工位；接入身份以主服务端指派为准">临时</span>
            <em :class="{ offline: !serverOk }">{{ serverOk ? "就绪" : "服务断开" }}</em>
          </span>
        </div>
        <div class="topbar-right">
          <span class="sp" />
          <button
            v-if="session.defaultPassword"
            class="warn-chip"
            type="button"
            title="当前账号仍在使用初始密码，建议立即修改"
            @click="modals.passwordOpen = true"
          >
            ⚠ <span class="w-full">仍在使用初始密码，点击修改</span><span class="w-short">初始密码待修改</span>
          </button>
          <span id="current-time" class="num">{{ now }}</span>
          <button
            class="btn btn-small"
            :class="sound.enabled ? 'btn-secondary' : 'btn-danger-ghost'"
            type="button"
            :title="sound.enabled ? '声音提示：开（点击关闭）' : '声音提示：关（点击开启）'"
            :aria-label="sound.enabled ? '关闭声音提示' : '开启声音提示'"
            @click="toggleSound"
          ><NavIcon :name="sound.enabled ? 'sound-on' : 'sound-off'" /></button>
          <span class="role-badge" :class="session.user.role">{{ roleText(session.user.role) }}</span>
        </div>
      </header>
      <!-- 调试模式横幅：系统设置里打开后常显，提醒在场所有人这台终端的数据不出本机 -->
      <div v-if="debugMode" class="debug-banner" role="status">
        <span class="debug-banner-dot" />
        调试模式运行中 — 数据同步与自动上报已停用，测试数据只保存在本机（设置页可切回正式模式）
      </div>
      <div class="page-container">
        <router-view />
      </div>
    </main>
    <PasswordModal />
  </div>
</template>
