<script setup lang="ts">
/**
 * 应用骨架：登录页直接渲染路由；登录后展示「侧边栏 + 顶栏 + 内容区」工作台。
 * 负责：实时时钟、后端健康轮询（驱动侧边栏连通状态灯）、按角色过滤导航。
 */
import { computed, onMounted, onUnmounted, ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import { api, setConnectivityHandler } from "./lib/api";
import { roleText } from "./lib/format";
import { navItems } from "./router";
import { data } from "./stores/data";
import { modals } from "./stores/modals";
import { hasFeature, logout, session } from "./stores/session";
import CarveraDatalist from "./components/CarveraDatalist.vue";
import LocalFilePicker from "./components/LocalFilePicker.vue";
import NavIcon from "./components/NavIcon.vue";
import PasswordModal from "./components/PasswordModal.vue";
import ReportModal from "./components/ReportModal.vue";
import ToastHost from "./components/ToastHost.vue";

const route = useRoute();
const router = useRouter();
const now = ref(new Date().toLocaleString("zh-CN", { hour12: false }));
const serverOk = ref(true);
let clock = 0;
let healthPoll = 0;

async function checkHealth() {
  try {
    const health = await api<{ station: string }>("/api/health");
    if (!data.settings) data.settings = { station_id: health.station, operator: "", sn_pattern: "", max_retests: 3, auto_upload: false };
    serverOk.value = true;
  } catch {
    serverOk.value = false;
  }
}

async function onLogout() {
  await logout();
  router.push("/login");
}

onMounted(async () => {
  clock = window.setInterval(() => { now.value = new Date().toLocaleString("zh-CN", { hour12: false }); }, 1000);
  // 任何接口请求都会刷新连通状态；周期健康检查让指示器在服务恢复后自动转绿
  setConnectivityHandler((online) => { serverOk.value = online; });
  healthPoll = window.setInterval(checkHealth, 15000);
  await checkHealth();
});
onUnmounted(() => {
  window.clearInterval(clock);
  window.clearInterval(healthPoll);
  setConnectivityHandler(() => {});
});

const currentNav = computed(() => navItems.find((item) => item.path === route.path));
const visibleNav = computed(() =>
  navItems.filter((item) => (item.adminOnly ? session.user?.role === "admin" : hasFeature(item.feature))),
);
const stationLabel = computed(() => data.settings?.station_id || "STATION-01");
</script>

<template>
  <!-- 全局悬浮组件：Toast 通知、Carvera 文件下拉、本地文件选择器、报告弹窗 -->
  <ToastHost />
  <CarveraDatalist />
  <LocalFilePicker />
  <ReportModal @uploaded="data.reportsVersion += 1" />

  <!-- 公共路由（登录页）：不套工作台骨架，直接渲染 -->
  <router-view v-if="route.meta.public" />

  <!-- 工作台骨架：左侧固定导航栏 + 右侧毛玻璃顶栏与页面内容 -->
  <div v-else-if="session.user" class="app-shell">
    <aside class="sidebar">
      <!-- 品牌标识：发光柱状 Logo + 系统名称 -->
      <div class="brand">
        <div class="brand-mark"><span /><span /><span /></div>
        <div><strong>PILOT</strong><small>PRODUCTION TEST OS</small></div>
      </div>
      <!-- 当前工位卡：显示后端配置的工位编号与就绪状态 -->
      <div class="station-card">
        <span class="eyebrow">当前工位</span>
        <strong>{{ stationLabel }}</strong>
        <span class="station-online"><i />系统就绪</span>
      </div>
      <!-- 功能导航：按角色与功能授权过滤；激活项带渐变胶囊与发光指示条 -->
      <div class="nav-section">功能导航</div>
      <nav class="main-nav" aria-label="主导航">
        <RouterLink
          v-for="(item, index) in visibleNav"
          :key="item.path"
          :to="item.path"
          class="nav-item"
          :class="{ active: route.path === item.path }"
        >
          <NavIcon :name="item.icon" />
          <span>{{ item.title }}</span>
          <small>{{ String(index + 1).padStart(2, "0") }}</small>
        </RouterLink>
      </nav>
      <!-- 用户会话：头像、姓名角色、修改密码与退出 -->
      <div class="user-session">
        <span class="user-avatar">{{ (session.user.display_name || "—").slice(0, 1).toUpperCase() }}</span>
        <div>
          <strong>{{ session.user.display_name }}</strong>
          <small>{{ roleText(session.user.role) }} · {{ session.user.username }}</small>
        </div>
        <button title="修改密码" @click="modals.passwordOpen = true">密码</button>
        <button title="退出登录" @click="onLogout">退出</button>
      </div>
      <!-- 页脚：后端连通状态灯（随健康检查自动变色）与版本号 -->
      <div class="sidebar-footer">
        <div class="server-state"><i :class="{ offline: !serverOk }" /><span>{{ serverOk ? "后端服务已连接" : "后端服务连接失败" }}</span></div>
        <span>v0.5.0</span>
      </div>
    </aside>

    <main class="main-content">
      <!-- 顶栏：页面标题/副标题 + 实时时钟 + 角色与环境徽标 -->
      <header class="topbar">
        <div>
          <h1>{{ currentNav?.title || route.meta.title }}</h1>
          <p>{{ currentNav?.subtitle || route.meta.subtitle }}</p>
        </div>
        <div class="topbar-right">
          <span id="current-time">{{ now }}</span>
          <span class="role-badge">{{ roleText(session.user.role) }}</span>
          <span class="env-badge">PRODUCTION</span>
        </div>
      </header>
      <div class="page-container">
        <router-view />
      </div>
    </main>
    <PasswordModal />
  </div>
</template>
