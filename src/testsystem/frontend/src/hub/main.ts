/**
 * 控制台入口：挂载根组件、注册 hash 路由，引入终端的设计系统（共用控件）和控制台主题。
 * 启动前先问一次 /api/health 拿到角色——厂内主服务端还是云端汇总，决定显示哪一套导航。
 */
import { createApp } from "vue";
import App from "./App.vue";
import { api, setUnauthorizedHandler } from "../lib/api";
import { router } from "./router";
import { hubMode } from "../stores/hubMode";
import { session } from "../stores/session";
import { setRole, hubConsole, loadSites } from "./stores/console";
import { startHealthRoleSync } from "../lib/healthRoleSync";
import type { Health } from "./types";
import "../styles/main.css";
import "./hub.css";

hubMode.enabled = true;

// 401 统一处理：清空会话并回到登录页（登录/会话探测接口自身除外，见 lib/api.ts）
setUnauthorizedHandler(() => {
  session.user = null;
  if (router.currentRoute.value.path !== "/login") router.push("/login");
});

function applyHealth(health: Health) {
  setRole(health.role === "cloud" ? "cloud" : "hub");
  hubConsole.version = health.version || "";
  hubMode.cloud = hubConsole.cloud;
  if (hubConsole.cloud && session.user) {
    void loadSites().finally(() => { hubConsole.scope += 1; });
  } else {
    hubConsole.scope += 1;
  }
}

async function bootstrap() {
  const initialTarget = window.location.hash.replace(/^#/, "") || "/";
  let initialReady = false;
  try {
    const health = await api<Health>("/api/health", { timeoutMs: 4000 });
    applyHealth(health);
    initialReady = true;
  } catch {
    // 先挂载可用界面，同时按退避持续重试角色探测；成功后纠正 role/cloud/sites/scope 并重新定位原目标页
  }
  hubMode.cloud = hubConsole.cloud;
  createApp(App).use(router).mount("#app");
  if (!initialReady) {
    const stop = startHealthRoleSync(
      () => api<Health>("/api/health", { timeoutMs: 4000 }),
      (health) => {
        applyHealth(health);
        void router.isReady().then(() => {
          const target = initialTarget.startsWith("/") ? initialTarget : "/";
          if (router.currentRoute.value.fullPath !== target) void router.replace(target);
        });
      },
    );
    window.addEventListener("pagehide", stop, { once: true });
  }
}

void bootstrap();
