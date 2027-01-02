/**
 * 控制台的路由与导航：navItems 同时驱动侧边栏和 hash 路由。
 *
 * 除「账号权限」固定仅管理员外，所有导航页都绑定一个功能键，由管理员在账号权限页按账号勾选分配
 * （管理员恒可见全部页面）。厂内主服务端与云端角色各有专有的页面。
 */
import { createRouter, createWebHashHistory } from "vue-router";
import type { Component } from "vue";
import { hasFeature, probeSession, session } from "../stores/session";
import { toast } from "../stores/toast";
import { installChunkLoadRecovery } from "../lib/chunkRecovery";
import { resolveSafeLanding } from "../lib/redirectGuard";
import { hubConsole } from "./stores/console";

declare module "vue-router" {
  interface RouteMeta {
    /** 只在厂内主服务端上有（云端没有固件、终端、上报） */
    hubOnly?: boolean;
    /** 只在云端角色上有（站点管理） */
    cloudOnly?: boolean;
  }
}

export const navGroups = [
  { key: "data", label: "数据" },
  { key: "engineer", label: "工程" },
  { key: "system", label: "系统" },
] as const;
export type NavGroupKey = (typeof navGroups)[number]["key"];

export interface NavItem {
  path: string;
  name: string;
  title: string;
  subtitle: string;
  icon: string;
  /** 所需功能键（空串 = 不按功能键限制，仅与 adminOnly 搭配） */
  feature: string;
  adminOnly: boolean;
  /** 只在厂内主服务端上有（云端没有固件、终端、上报） */
  hubOnly?: boolean;
  /** 只在云端角色上有（站点管理） */
  cloudOnly?: boolean;
  group: NavGroupKey;
}

export const navItems: readonly NavItem[] = [
  { path: "/", name: "dashboard", title: "生产看板", subtitle: "良率、一次通过率、产能、维修与工站实时状态", icon: "dashboard", feature: "dashboard", adminOnly: false, group: "data" },
  { path: "/stats/aging", name: "aging", title: "老化统计", subtitle: "老化台数、轮次通过率、失败原因与监控变量", icon: "clock", feature: "aging", adminOnly: false, group: "data" },
  { path: "/stats/flash", name: "flash", title: "烧录统计", subtitle: "烧录记录与烧录台任务的成功率、耗时与失败原因", icon: "bolt", feature: "flash", adminOnly: false, group: "data" },
  { path: "/stats/items", name: "items", title: "测试项分析", subtitle: "每个测试项的通过率、耗时、重试率与 SPC 能力", icon: "trend-items", feature: "items", adminOnly: false, group: "data" },
  { path: "/stats/duration", name: "duration", title: "整机时长统计", subtitle: "测完全部测试项的 SN 机器的整机耗时、时长分布与单台明细", icon: "clock", feature: "items", adminOnly: false, group: "data" },
  { path: "/stats/camera", name: "camera", title: "摄像头统计", subtitle: "摄像头各项通过率与一次通过率、画质指标分布与失败抓图", icon: "eye", feature: "camera", adminOnly: false, group: "data" },
  { path: "/stats/stations", name: "stations", title: "工站效率", subtitle: "在线、利用率、各状态时长、测试量与节拍", icon: "station-stats", feature: "stations", adminOnly: false, group: "data" },
  { path: "/stats/audit", name: "audit", title: "操作日志", subtitle: "终端与控制台上的操作：谁、在哪台、做了什么", icon: "audit", feature: "audit", adminOnly: false, group: "data" },
  { path: "/trace", name: "trace", title: "SN 追溯", subtitle: "一颗 SN 的扫码、测试、烧录、老化、维修全过程", icon: "search", feature: "trace", adminOnly: false, group: "data" },
  { path: "/flows", name: "flows", title: "脚本库", subtitle: "流程脚本资产管理：上传导入、版本与编辑入口统一管理", icon: "flow", feature: "scripts", adminOnly: false, group: "engineer" },
  { path: "/deploy", name: "deploy", title: "工站部署", subtitle: "流程下发与终端同步状态：按工站聚合、发布中心批量下发", icon: "deploy", feature: "scripts", adminOnly: false, group: "engineer" },
  { path: "/master", name: "master", title: "产品与工站", subtitle: "维护产品型号与工站主数据，保存即下发", icon: "factory", feature: "scripts", adminOnly: false, group: "engineer" },
  { path: "/comm-items", name: "comm-items", title: "通讯项目录", subtitle: "登记流程引用的通讯项（名字 / 协议 / 显示名）；连接参数在终端上填", icon: "signal", feature: "scripts", adminOnly: false, group: "engineer" },
  { path: "/firmware", name: "firmware", title: "固件仓库", subtitle: "上传固件并释放到全部终端，查看校验和与引用", icon: "chip", feature: "firmware", adminOnly: false, hubOnly: true, group: "engineer" },
  { path: "/machine-files", name: "machine-files", title: "机器文件库", subtitle: "出厂 TF 卡源文件按机型分库管理，终端按 sha256 差异自动拉取", icon: "chip", feature: "scripts", adminOnly: false, hubOnly: true, group: "engineer" },
  { path: "/repairs", name: "repairs", title: "维修登记", subtitle: "登记不良、原因、措施与维修结果，维护不良代码", icon: "wrench", feature: "repairs", adminOnly: false, group: "engineer" },
  { path: "/reports", name: "reports", title: "测试报告", subtitle: "全部终端上传的测试报告：筛选、详情与回收站", icon: "file-text", feature: "reports", adminOnly: false, group: "engineer" },
  { path: "/exports", name: "exports", title: "数据导出", subtitle: "报告包 / PDF / 明细 / 校准表 / 图像按条件打包导出", icon: "download", feature: "reports", adminOnly: false, group: "engineer" },
  { path: "/terminals", name: "terminals", title: "终端管理", subtitle: "设置终端怎么接入（接入码 / 开放接入 / 自动发现）、发接入码、启用或停用", icon: "terminal", feature: "terminals", adminOnly: false, hubOnly: true, group: "system" },
  { path: "/sites", name: "sites", title: "站点管理", subtitle: "登记各厂的 Hub，生成站点接入凭证", icon: "cloud", feature: "sites", adminOnly: false, cloudOnly: true, group: "system" },
  { path: "/uplink", name: "uplink", title: "云端上报", subtitle: "把本厂的数据上报到云端汇总服务，查看队列与失败", icon: "cloud-up", feature: "uplink", adminOnly: false, hubOnly: true, group: "system" },
  { path: "/users", name: "users", title: "账号权限", subtitle: "管理登录账号、角色与功能分配（仅管理员）", icon: "users", feature: "", adminOnly: true, group: "system" },
  { path: "/update", name: "update", title: "系统更新", subtitle: "上传或从 GitHub 拉取更新包发布给终端，查看各终端版本，本机自更新", icon: "download", feature: "update", adminOnly: false, group: "system" },
  { path: "/system", name: "system", title: "系统概览", subtitle: "数据量、存储占用、版本与看板设置", icon: "server", feature: "system", adminOnly: false, group: "system" },
];

const pages: Record<string, () => Promise<{ default: Component }>> = {
  dashboard: () => import("./pages/DashboardPage.vue"),
  aging: () => import("./pages/AgingStatsPage.vue"),
  flash: () => import("./pages/FlashStatsPage.vue"),
  items: () => import("./pages/ItemStatsPage.vue"),
  duration: () => import("./pages/DurationStatsPage.vue"),
  camera: () => import("./pages/CameraStatsPage.vue"),
  stations: () => import("./pages/StationStatsPage.vue"),
  audit: () => import("./pages/AuditStatsPage.vue"),
  trace: () => import("./pages/TracePage.vue"),
  flows: () => import("./pages/FlowsPage.vue"),
  deploy: () => import("./pages/DeploymentsPage.vue"),
  master: () => import("./pages/MasterDataPage.vue"),
  "comm-items": () => import("./pages/CommItemsPage.vue"),
  firmware: () => import("./pages/FirmwarePage.vue"),
  "machine-files": () => import("./pages/MachineFilesPage.vue"),
  repairs: () => import("./pages/RepairsPage.vue"),
  reports: () => import("./pages/ReportsPage.vue"),
  exports: () => import("./pages/ExportCenterPage.vue"),
  terminals: () => import("./pages/DevicesPage.vue"),
  sites: () => import("./pages/SitesPage.vue"),
  uplink: () => import("./pages/UplinkPage.vue"),
  users: () => import("./pages/UsersPage.vue"),
  update: () => import("./pages/UpdatePage.vue"),
  system: () => import("./pages/SystemPage.vue"),
};

export const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: "/login", component: () => import("./pages/LoginPage.vue"), meta: { public: true, title: "登录" } },
    ...navItems.map((item) => ({
      path: item.path,
      name: item.name,
      component: pages[item.name],
      meta: { title: item.title, subtitle: item.subtitle, feature: item.feature, adminOnly: item.adminOnly, hubOnly: item.hubOnly, cloudOnly: item.cloudOnly },
    })),
    { path: "/no-access", component: () => import("../pages/NoAccessPage.vue"), meta: { noAccess: true, title: "未分配功能" } },
    { path: "/:pathMatch(.*)*", redirect: "/" },
  ],
  scrollBehavior: () => ({ top: 0 }),
});

router.beforeEach(async (to) => {
  if (!session.probed) await probeSession();
  if (to.meta.public) return session.user ? landingPath(String(to.query.redirect || "/")) : true;
  if (!session.user) return { path: "/login", query: { redirect: to.fullPath } };
  if (to.meta.noAccess) return true;
  if (to.meta.adminOnly && session.user.role !== "admin") return firstAllowedPath();
  if ((to.meta.hubOnly && hubConsole.cloud) || (to.meta.cloudOnly && !hubConsole.cloud)) return firstAllowedPath();
  if (to.meta.feature && !hasFeature(to.meta.feature)) return firstAllowedPath();
  return true;
});

installChunkLoadRecovery(router, { onNotify: (msg) => toast(msg, "error") });

/** 当前用户能不能看到某个导航页。 */
export function canOpen(item: NavItem): boolean {
  if (item.adminOnly && session.user?.role !== "admin") return false;
  if ((item.hubOnly && hubConsole.cloud) || (item.cloudOnly && !hubConsole.cloud)) return false;
  return !item.feature || hasFeature(item.feature);
}

/** 无权限访问时的回退落点：当前用户可见的第一个导航页；一个页面都看不到时落到提示页。 */
export function firstAllowedPath(): string {
  const first = navItems.find(canOpen);
  return first ? first.path : "/no-access";
}

/** 首次进入时的落点：上次的地址是站内可见导航页才回那里，否则落到第一个可访问页面（拒绝外部 URL / 开放跳转）。 */
export function landingPath(from: string): string {
  return resolveSafeLanding(from, {
    resolve: (target) => router.resolve(target),
    isAllowedPath: (path) => {
      const item = navItems.find((entry) => entry.path === path);
      return Boolean(item && canOpen(item));
    },
    fallback: firstAllowedPath(),
  });
}
