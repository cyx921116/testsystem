/**
 * 路由与主导航定义：navItems 同时驱动侧边栏导航与 hash 路由注册；
 * 全局守卫负责会话探测、登录重定向与按角色/功能键的访问控制。
 */
import { createRouter, createWebHashHistory } from "vue-router";
import { hasFeature, probeSession, session } from "./stores/session";
import LoginPage from "./pages/LoginPage.vue";
import ProductionPage from "./pages/ProductionPage.vue";
import ScriptsPage from "./pages/ScriptsPage.vue";
import ProtocolsPage from "./pages/ProtocolsPage.vue";
import ManualPage from "./pages/ManualPage.vue";
import FirmwarePage from "./pages/FirmwarePage.vue";
import MesPage from "./pages/MesPage.vue";
import NoAccessPage from "./pages/NoAccessPage.vue";
import ReportsPage from "./pages/ReportsPage.vue";
import UsersPage from "./pages/UsersPage.vue";

declare module "vue-router" {
  interface RouteMeta {
    public?: boolean;
    title?: string;
    subtitle?: string;
    feature?: string;
    adminOnly?: boolean;
    noAccess?: boolean;
  }
}

/** 主导航项：path 即 hash 路由，title/subtitle 显示在顶栏；feature 为所需功能键（管理员全量可见），
 *  adminOnly 仅账号权限页使用（功能分配不开放）。 */
export const navItems = [
  { path: "/", name: "production", title: "生产测试", subtitle: "扫描产品 SN，执行测试并绑定唯一报告", icon: "production", feature: "production", adminOnly: false },
  { path: "/scripts", name: "scripts", title: "流程编排", subtitle: "低代码编辑测试逻辑，后端统一编译执行", icon: "scripts", feature: "scripts", adminOnly: false },
  { path: "/protocols", name: "protocols", title: "通讯配置", subtitle: "管理串口、总线、网络与调试器连接，页底查看 Carvera 通讯日志", icon: "protocols", feature: "protocols", adminOnly: false },
  { path: "/manual", name: "manual", title: "手动控制", subtitle: "Carvera 设备指令面板：状态监控与全部规约指令", icon: "manual", feature: "manual", adminOnly: false },
  { path: "/firmware", name: "firmware", title: "固件烧录", subtitle: "登记固件入仓，选择烧录后端并验证连接", icon: "firmware", feature: "firmware", adminOnly: false },
  { path: "/mes", name: "mes", title: "MES 集成", subtitle: "配置报告报文、接口与工位上传策略", icon: "mes", feature: "mes", adminOnly: false },
  { path: "/reports", name: "reports", title: "报告中心", subtitle: "按 SN 追溯测试数据与 MES 上传状态", icon: "reports", feature: "reports", adminOnly: false },
  { path: "/users", name: "users", title: "账号权限", subtitle: "管理登录账号、角色与功能分配", icon: "users", feature: "", adminOnly: true },
] as const;

export const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: "/login", component: LoginPage, meta: { public: true, title: "登录" } },
    ...navItems.map((item) => ({
      path: item.path,
      component: { production: ProductionPage, scripts: ScriptsPage, protocols: ProtocolsPage, manual: ManualPage, firmware: FirmwarePage, mes: MesPage, reports: ReportsPage, users: UsersPage }[item.name],
      meta: { title: item.title, subtitle: item.subtitle, feature: item.feature, adminOnly: item.adminOnly },
    })),
    // 登录成功但没有任何可见功能的账号的落点（守卫不再在 / 与 /login 之间来回重定向）
    { path: "/no-access", component: NoAccessPage, meta: { noAccess: true, title: "未分配功能", subtitle: "请联系管理员为当前账号分配功能" } },
    { path: "/:pathMatch(.*)*", redirect: "/" },
  ],
});

router.beforeEach(async (to) => {
  if (!session.probed) await probeSession();
  if (to.meta.public) return session.user ? "/" : true;
  if (!session.user) return "/login";
  if (to.meta.noAccess) return true;
  if (to.meta.adminOnly && session.user.role !== "admin") return firstAllowedPath();
  if (to.meta.feature && !hasFeature(to.meta.feature)) return firstAllowedPath();
  return true;
});

/** 无权限访问时的回退落点：当前用户可见的第一个导航页；一个功能都没有时落到提示页。 */
export function firstAllowedPath(): string {
  const first = navItems.find((item) => (item.adminOnly ? session.user?.role === "admin" : hasFeature(item.feature)));
  return first ? first.path : "/no-access";
}
