/**
 * 路由与主导航定义：navItems 同时驱动侧边栏导航与 hash 路由注册；
 * 全局守卫负责会话探测、登录重定向与按角色/功能键的访问控制。
 *
 * 导航按使用场景分三组（group）：产线上天天用的“生产执行”、工程师维护用的“工程配置”、
 * 管理员才看的“系统”；组内顺序即侧边栏顺序。
 */
import { createRouter, createWebHashHistory } from "vue-router";
import { installChunkLoadRecovery } from "./lib/chunkRecovery";
import { toast } from "./stores/toast";
import { hasFeature, probeSession, session } from "./stores/session";
import LoginPage from "./pages/LoginPage.vue";
import ProductionPage from "./pages/ProductionPage.vue";
import ScriptsPage from "./pages/ScriptsPage.vue";
import ProtocolsPage from "./pages/ProtocolsPage.vue";
import DeviceConsolePage from "./pages/DeviceConsolePage.vue";
import FirmwarePage from "./pages/FirmwarePage.vue";
import FlashPage from "./pages/FlashPage.vue";
import MesPage from "./pages/MesPage.vue";
import SyncPage from "./pages/SyncPage.vue";
import NoAccessPage from "./pages/NoAccessPage.vue";
import ReportsPage from "./pages/ReportsPage.vue";
import AgingPage from "./pages/AgingPage.vue";
import UsersPage from "./pages/UsersPage.vue";
import SettingsPage from "./pages/SettingsPage.vue";
import UpdatePage from "./pages/UpdatePage.vue";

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

/** 导航分组：键用于侧边栏分组渲染，label 为分组标题。 */
export const navGroups = [
  { key: "run", label: "生产执行" },
  { key: "setup", label: "工程配置" },
  { key: "system", label: "系统" },
] as const;
export type NavGroupKey = (typeof navGroups)[number]["key"];

/** 主导航项：path 即 hash 路由；feature 为所需功能键（管理员全量可见），
 *  adminOnly 仅管理员可见（账号权限、系统设置），group 决定在侧边栏的哪个分组里。 */
export const navItems = [
  { path: "/", name: "production", title: "生产测试", subtitle: "扫描产品 SN，执行测试并生成报告", icon: "production", glyph: "▶", feature: "production", adminOnly: false, group: "run" },
  { path: "/flash", name: "flash", title: "烧录台", subtitle: "按通道并行烧录固件：多工位同时进行，逐任务进度与追溯", icon: "bolt", glyph: "⚡", feature: "flash", adminOnly: false, group: "run" },
  { path: "/aging", name: "aging", title: "老化测试", subtitle: "多通道并行循环执行测试流程，逐通道监控与记录", icon: "aging", glyph: "♨", feature: "aging", adminOnly: false, group: "run" },
  { path: "/reports", name: "reports", title: "报告中心", subtitle: "按 SN 追溯测试数据与 MES 上传状态", icon: "reports", glyph: "▤", feature: "reports", adminOnly: false, group: "run" },
  { path: "/scripts", name: "scripts", title: "流程编排", subtitle: "低代码编辑测试逻辑，后端统一编译执行", icon: "scripts", glyph: "⌘", feature: "scripts", adminOnly: false, group: "setup" },
  { path: "/protocols", name: "protocols", title: "通讯配置", subtitle: "管理串口、总线、网络与调试器连接，页底查看 Carvera 通讯日志", icon: "protocols", glyph: "⇄", feature: "protocols", adminOnly: false, group: "setup" },
  { path: "/device", name: "device", title: "设备操控", subtitle: "手动控制、设备诊断与机器配置：同一连接三个标签页切换", icon: "manual", glyph: "✛", feature: "manual", adminOnly: false, group: "setup" },
  { path: "/firmware", name: "firmware", title: "固件烧录", subtitle: "登记固件入仓，配置烧录通道（烧录方式/器件参数）并验证连接", icon: "firmware", glyph: "▣", feature: "firmware", adminOnly: false, group: "setup" },
  { path: "/mes", name: "mes", title: "MES 集成", subtitle: "配置报告报文与接口，维护产品/工站主数据", icon: "mes", glyph: "☁", feature: "mes", adminOnly: false, group: "system" },
  { path: "/sync", name: "sync", title: "数据同步", subtitle: "主数据汇聚与终端分发：连接主服务端，查看队列、冲突与失败", icon: "sync", glyph: "⟳", feature: "sync", adminOnly: false, group: "system" },
  { path: "/settings", name: "settings", title: "系统设置", subtitle: "工位策略、数据备份与操作日志", icon: "settings", glyph: "⚙", feature: "", adminOnly: true, group: "system" },
  { path: "/update", name: "update", title: "软件更新", subtitle: "自助更新终端软件：运行中禁装，空闲时一键更新并重启", icon: "download", glyph: "↓", feature: "update", adminOnly: false, group: "system" },
  { path: "/users", name: "users", title: "账号权限", subtitle: "管理登录账号、角色与功能分配", icon: "users", glyph: "👤", feature: "", adminOnly: true, group: "system" },
] as const;

const pageComponents = {
  production: ProductionPage,
  flash: FlashPage,
  scripts: ScriptsPage,
  protocols: ProtocolsPage,
  device: DeviceConsolePage,
  firmware: FirmwarePage,
  mes: MesPage,
  sync: SyncPage,
  reports: ReportsPage,
  aging: AgingPage,
  users: UsersPage,
  settings: SettingsPage,
  update: UpdatePage,
} as const;

export const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: "/login", component: LoginPage, meta: { public: true, title: "登录" } },
    ...navItems.map((item) => ({
      path: item.path,
      component: pageComponents[item.name],
      meta: { title: item.title, subtitle: item.subtitle, feature: item.feature, adminOnly: item.adminOnly },
    })),
    // 合并前的旧路径重定向到设备操控对应标签（老书签不断链）
    { path: "/manual", redirect: { path: "/device", query: { tab: "manual" } } },
    { path: "/diagnostics", redirect: { path: "/device", query: { tab: "diagnostics" } } },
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

installChunkLoadRecovery(router, { onNotify: (msg) => toast(msg, "error") });

/** 无权限访问时的回退落点：当前用户可见的第一个导航页；一个功能都没有时落到提示页。 */
export function firstAllowedPath(): string {
  const first = navItems.find((item) => (item.adminOnly ? session.user?.role === "admin" : hasFeature(item.feature)));
  return first ? first.path : "/no-access";
}
