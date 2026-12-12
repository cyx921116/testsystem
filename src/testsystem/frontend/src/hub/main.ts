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
import { setRole, hubConsole } from "./stores/console";
import type { Health } from "./types";
import "../styles/main.css";
import "./hub.css";

hubMode.enabled = true;

// 401 统一处理：清空会话并回到登录页（登录/会话探测接口自身除外，见 lib/api.ts）
setUnauthorizedHandler(() => {
  session.user = null;
  if (router.currentRoute.value.path !== "/login") router.push("/login");
});

async function bootstrap() {
  try {
    const health = await api<Health>("/api/health");
    setRole(health.role === "cloud" ? "cloud" : "hub");
    hubConsole.version = health.version || "";
  } catch {
    // 服务没起来或正在重启：按厂内主服务端进入，页面上的请求会给出“无法连接后端服务”的提示
  }
  hubMode.cloud = hubConsole.cloud;
  createApp(App).use(router).mount("#app");
}

void bootstrap();
