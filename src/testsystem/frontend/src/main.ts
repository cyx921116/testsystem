/** 前端入口：挂载根组件、注册 hash 路由，并引入全局设计系统样式。 */
import { createApp } from "vue";
import App from "./App.vue";
import { router } from "./router";
import { session } from "./stores/session";
import { setUnauthorizedHandler } from "./lib/api";
import "@vue-flow/core/dist/style.css";
import "@vue-flow/core/dist/theme-default.css";
import "@vue-flow/controls/dist/style.css";
import "@vue-flow/minimap/dist/style.css";
import "./styles/main.css";

// 401 统一处理：清空会话并回到登录页（登录/会话探测接口自身除外，见 lib/api.ts）
setUnauthorizedHandler(() => {
  session.user = null;
  if (router.currentRoute.value.path !== "/login") router.push("/login");
});

createApp(App).use(router).mount("#app");
