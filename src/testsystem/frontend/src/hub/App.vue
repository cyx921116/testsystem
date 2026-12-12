<script setup lang="ts">
/**
 * 控制台骨架：登录页直接渲染路由；登录后是「侧边栏导航 + 顶栏 + 内容区」。
 * 顶栏：当前页标题、站点切换（云端）、服务连通状态、时钟、大屏模式、角色；
 * 另外负责云端角色下“换站点”的联动：按条目操作的接口自动带上 ?site=，页面立即重新拉取。
 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { setConnectivityHandler, setScopedQuery } from "../lib/api";
import { roleText } from "../lib/format";
import { logout, session } from "../stores/session";
import { modals } from "../stores/modals";
import ConfirmDialog from "../components/ConfirmDialog.vue";
import PasswordModal from "../components/PasswordModal.vue";
import ToastHost from "../components/ToastHost.vue";
import Icon from "./Icon.vue";
import { canOpen, navGroups, navItems } from "./router";
import { hubConsole, loadSites, setSite, siteParam } from "./stores/console";
import { loadOptions } from "./stores/options";

const route = useRoute();
const router = useRouter();
const now = ref("");
const serverOk = ref(true);
const wall = ref(false);
let clock = 0;

/** 云端角色下这些接口要带上当前站点（复用的流程编排页自己拼的地址不用逐处改） */
const SITE_SCOPES = ["/api/scripts", "/api/mes/products", "/api/mes/stations", "/api/comm-items", "/api/repairs", "/api/repair-codes"];

const groups = computed(() =>
  navGroups
    .map((group) => ({ ...group, items: navItems.filter((item) => item.group === group.key && canOpen(item)) }))
    .filter((group) => group.items.length),
);
const roleChip = computed(() => (hubConsole.cloud ? "云端汇总" : "主服务端"));

async function onLogout() {
  await logout();
  router.push("/login");
}

/** 云端换了站点：按条目操作的接口都带上 ?site=，筛选用主数据与当前页面跟着换。 */
function applyScope() {
  const code = siteParam();
  for (const prefix of SITE_SCOPES) setScopedQuery(prefix, code ? `site=${encodeURIComponent(code)}` : "");
  void loadOptions(true);
  hubConsole.scope += 1;
}
watch(() => hubConsole.site, applyScope);

watch(() => session.user, (user) => { if (user) { void loadSites(); applyScope(); } }, { immediate: true });

/** 大屏模式：收起导航和顶栏，字号放大，适合挂在车间大屏上一直开着。 */
async function toggleWall() {
  wall.value = !wall.value;
  syncWall();
  if (wall.value) {
    try {
      await document.documentElement.requestFullscreen?.();
    } catch {
      // 宿主不允许全屏（内嵌浏览器）：只做页面内的大屏布局
    }
  } else if (document.fullscreenElement) {
    void document.exitFullscreen().catch(() => undefined);
  }
}

function syncWall() {
  document.documentElement.classList.toggle("wall", wall.value);
  // 图表按容器的实际像素画：布局变了要重量一次
  window.dispatchEvent(new Event("resize"));
}

function onFullscreenChange() {
  // 用户按 Esc 退出了浏览器全屏：大屏布局一起退出
  if (!document.fullscreenElement && wall.value) {
    wall.value = false;
    syncWall();
  }
}

function onKeydown(event: KeyboardEvent) {
  if (event.key === "Escape" && wall.value && !document.fullscreenElement && !modals.passwordOpen) {
    wall.value = false;
    syncWall();
  }
}

onMounted(() => {
  clock = window.setInterval(() => { now.value = new Date().toLocaleString("zh-CN", { hour12: false }); }, 1000);
  now.value = new Date().toLocaleString("zh-CN", { hour12: false });
  setConnectivityHandler((online) => { serverOk.value = online; });
  document.addEventListener("fullscreenchange", onFullscreenChange);
  window.addEventListener("keydown", onKeydown);
});
onUnmounted(() => {
  window.clearInterval(clock);
  setConnectivityHandler(() => {});
  document.removeEventListener("fullscreenchange", onFullscreenChange);
  window.removeEventListener("keydown", onKeydown);
  document.documentElement.classList.remove("wall");
});
</script>

<template>
  <!-- 全局悬浮组件：Toast 通知、确认框、修改密码 -->
  <ToastHost />
  <ConfirmDialog />
  <PasswordModal />

  <!-- 公共路由（登录页）：不套工作台骨架，直接渲染 -->
  <router-view v-if="route.meta.public" />

  <!-- 工作台骨架：左侧固定导航栏 + 顶栏与页面内容 -->
  <div v-else-if="session.user" class="console-shell">
    <aside class="console-sidebar">
      <div class="console-brand">
        <span class="console-brand-mark" />
        <div><strong>PILOT</strong><small>{{ hubConsole.cloud ? "CLOUD DATA HUB" : "TEST DATA CLOUD" }}</small></div>
      </div>
      <nav class="console-nav" aria-label="主导航">
        <div v-for="group in groups" :key="group.key" class="nav-group">
          <div class="nav-group-label">{{ group.label }}</div>
          <RouterLink
            v-for="item in group.items" :key="item.path" :to="item.path"
            class="nav-item" :class="{ active: route.path === item.path }" :title="item.subtitle"
          >
            <Icon :name="item.icon" />
            <span>{{ item.title }}</span>
            <i v-if="item.name === 'dashboard'" class="nav-live" />
          </RouterLink>
        </div>
      </nav>
      <div class="console-user">
        <span class="console-user-avatar">{{ (session.user.display_name || session.user.username || "—").slice(0, 1).toUpperCase() }}</span>
        <div>
          <strong>{{ session.user.display_name || session.user.username }}</strong>
          <small>{{ roleText(session.user.role) }} · {{ session.user.username }}</small>
        </div>
        <div class="console-user-actions">
          <button type="button" title="修改密码" @click="modals.passwordOpen = true">密码</button>
          <button type="button" title="退出登录" @click="onLogout">退出</button>
        </div>
      </div>
    </aside>

    <div class="console-main">
      <header class="console-topbar">
        <h1>{{ route.meta.title }}</h1>
        <span class="subtle">{{ route.meta.subtitle }}</span>
        <div class="topbar-right">
          <label v-if="hubConsole.cloud" class="site-picker">
            站点
            <select class="input" aria-label="选择站点" :value="hubConsole.site" @change="setSite(($event.target as HTMLSelectElement).value)">
              <option value="">全部站点（合计）</option>
              <option v-for="site in hubConsole.sites" :key="site.code" :value="site.code">{{ site.name ? `${site.code} · ${site.name}` : site.code }}</option>
            </select>
          </label>
          <span
            class="topbar-stat"
            :title="serverOk ? `服务已连接${hubConsole.version ? `（v${hubConsole.version}）` : ''}` : '服务连接失败：页面上的数据停留在上一次刷新的结果，恢复后会自动续上'"
          >
            <i class="dot" :style="{ '--dot': serverOk ? 'var(--c-green)' : 'var(--fail)' }" />{{ serverOk ? "服务正常" : "服务断开" }}
          </span>
          <span class="topbar-clock num">{{ now }}</span>
          <button class="btn btn-secondary btn-small" type="button" :title="wall ? '退出大屏模式（Esc）' : '大屏模式：收起导航，适合挂在车间大屏上'" @click="toggleWall">
            <Icon :name="wall ? 'shrink' : 'expand'" />{{ wall ? "退出大屏" : "大屏" }}
          </button>
          <span class="role-chip" :class="{ cloud: hubConsole.cloud }">{{ roleChip }}</span>
        </div>
      </header>
      <div class="console-page" :class="`page-${String(route.name || '')}`">
        <router-view />
      </div>
    </div>
    <button v-if="wall" class="wall-exit" type="button" title="退出大屏模式（Esc）" @click="toggleWall"><Icon name="shrink" /></button>
  </div>
</template>

<style scoped>
.console-nav .nav-item svg { width: 17px; height: 17px; flex: none; opacity: .8; }
.console-nav .nav-item.active svg { opacity: 1; }
.topbar-right .btn svg { width: 14px; height: 14px; }
.wall-exit {
  position: fixed;
  right: 14px;
  top: 12px;
  z-index: 40;
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  border: 1px solid var(--border-strong);
  border-radius: 6px;
  background: var(--surface-glass);
  color: var(--text-2);
}
.wall-exit:hover { color: var(--primary-strong); }
.wall-exit svg { width: 16px; height: 16px; }
</style>
