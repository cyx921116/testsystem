/**
 * 控制台的全局状态：角色（厂内主服务端 / 云端汇总）、版本，以及云端角色下当前查看的站点。
 * 云端按站点分库：看板和统计不选站点时合并全部站点；流程、主数据这些按条目操作的页面要先选站点。
 */
import { reactive } from "vue";
import { api } from "../../lib/api";
import type { Role, Site } from "../types";

const SITE_KEY = "pilot.hub.site";

function savedSite(): string {
  try {
    return window.localStorage.getItem(SITE_KEY) || "";
  } catch {
    return "";
  }
}

export const hubConsole = reactive({
  role: "hub" as Role,
  /** 云端汇总服务（只读）还是厂内主服务端 */
  cloud: false,
  version: "",
  /** 云端角色下当前查看的站点编号；空串 = 全部站点 */
  site: savedSite(),
  sites: [] as Site[],
  /** 换站点、换筛选范围时 +1：页面把它算进轮询的触发条件，立即重新拉取 */
  scope: 0,
});

export function setRole(role: Role) {
  hubConsole.role = role;
  hubConsole.cloud = role === "cloud";
}

export function setSite(code: string) {
  hubConsole.site = code;
  try {
    if (code) window.localStorage.setItem(SITE_KEY, code);
    else window.localStorage.removeItem(SITE_KEY);
  } catch {
    /* 存不进去就只在本次会话里生效 */
  }
}

/**
 * 云端：取站点清单（登入后与增删站点后调用）。上次看的站点已经被删掉时回到“全部站点”。
 * 取不到（服务重启中）时保留原清单：下拉里先只有已有的站点，下一次进入页面会再取。
 */
export async function loadSites(): Promise<void> {
  if (!hubConsole.cloud) return;
  try {
    const sites = await api<Site[]>("/api/hub/sites");
    hubConsole.sites = sites;
    if (hubConsole.site && !sites.some((item) => item.code === hubConsole.site)) setSite("");
  } catch {
    // 连通状态由顶栏提示，这里不再弹提示
  }
}

/** 把筛选条件拼成查询串：空值不带。 */
export function buildQuery(params: Record<string, string | number | boolean | null | undefined>): string {
  const pairs = Object.entries(params).filter(([, value]) => value !== "" && value !== null && value !== undefined);
  if (!pairs.length) return "";
  return `?${pairs.map(([key, value]) => `${encodeURIComponent(key)}=${encodeURIComponent(String(value))}`).join("&")}`;
}

/** 站点参数：云端选了站点才带（厂内主服务端只有一个库，不用带）。 */
export function siteParam(): string {
  return hubConsole.cloud && hubConsole.site ? hubConsole.site : "";
}
