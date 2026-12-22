/**
 * 共享数据缓存：流程列表、主数据（产品/工站）、固件仓、工位策略；
 * reportsVersion 作为报告列表的刷新信号（执行台完成测试时自增）。
 */
import { reactive } from "vue";
import { api } from "../lib/api";
import { FIRMWARE_COMPONENTS } from "../lib/constants";
import type { FirmwareItem, FlasherProfiles, MasterItem, ScriptInfo, StationSettings } from "../lib/types";
import { toast } from "./toast";

/**
 * 跨页面共享数据：流程列表、产品/工站主数据、工位策略、固件仓。
 * 对应旧版 app.js 的 state 子集；各页面挂载时按需调用 load* 刷新。
 */
export const data = reactive({
  scripts: [] as ScriptInfo[],
  master: {
    products: [] as MasterItem[],
    stations: [] as MasterItem[],
    productsSync: null as string | null,
    stationsSync: null as string | null,
    mode: "simulator",
    /** 模拟数据开关（master_data.simulator_enabled）：关闭后模拟器不能同步、同步来的数据已清掉 */
    simulatorEnabled: true,
  },
  settings: null as StationSettings | null,
  firmware: [] as FirmwareItem[],
  /** 固件部件名单（固件管理页「部件管理」维护）：初值是种子默认，loadFirmware 时以后端为准 */
  firmwareComponents: [...FIRMWARE_COMPONENTS] as string[],
  /** 各部件在固件仓里被多少个版本引用（部件管理的删除保护与引用数展示用） */
  componentUsage: {} as Record<string, number>,
  /** 烧录通道（固件烧录页维护）：流程 flash 动作与烧录台按名字选用 */
  flashProfiles: null as FlasherProfiles | null,
  /** 运行完成时递增，报告中心监听后自动刷新列表。 */
  reportsVersion: 0,
  /** 这台电脑执行台记住的工位（多工位并行：工位跟电脑走，不跟账号走），见 savedStation/rememberStation。 */
  rememberedStation: "",
});

// ---------- 工位记忆（多工位并行） ----------
// 选中的工位存浏览器 localStorage，下次打开自动选中；同一台电脑上顶栏标签、执行台恢复共用这份值。
const STATION_MEMORY_KEY = "pilot.station";

/** 这台电脑上次用的工位；隐私模式禁用 localStorage 等场景返回空串（退回工位策略默认值）。 */
export function savedStation(): string {
  try {
    return window.localStorage.getItem(STATION_MEMORY_KEY) || "";
  } catch {
    return "";
  }
}

/** 记住工位：同时写响应式镜像（顶栏标签即时更新）和 localStorage（下次打开自动选中）。 */
export function rememberStation(code: string) {
  data.rememberedStation = code;
  try {
    window.localStorage.setItem(STATION_MEMORY_KEY, code);
  } catch {
    /* 存不进去就算了：只是失去“下次自动选中”的便利 */
  }
}

// 模块加载时把持久化的记忆灌进响应式镜像
data.rememberedStation = savedStation();

// ---------- 流程记忆（一个工站可以绑定多个流程） ----------
// 同一「产品 + 工站」下有多个流程时，记住这台电脑上次选用的那个，下次自动选中；只影响默认值，随时可以切换。
// 键是「产品型号|工站编号」，值是流程 ID，整份存一个 localStorage 键。
const FLOW_MEMORY_KEY = "pilot.flow";

function flowMemory(): Record<string, unknown> {
  try {
    const parsed = JSON.parse(window.localStorage.getItem(FLOW_MEMORY_KEY) || "{}");
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {};
  } catch {
    return {};
  }
}

/** 这台电脑在某个「产品 + 工站」下上次选用的流程 ID；没选过或存的那条已读不出来返回 null。 */
export function savedFlow(product: string, station: string): number | null {
  const id = flowMemory()[`${product}|${station}`];
  return typeof id === "number" ? id : null;
}

export function rememberFlow(product: string, station: string, scriptId: number) {
  try {
    window.localStorage.setItem(FLOW_MEMORY_KEY, JSON.stringify({ ...flowMemory(), [`${product}|${station}`]: scriptId }));
  } catch {
    /* 存不进去就算了：只是失去“下次自动选中”的便利 */
  }
}

export async function loadScripts() {
  data.scripts = await api<ScriptInfo[]>("/api/scripts");
}

export async function loadMasterData(silent = false) {
  try {
    const [products, stations] = await Promise.all([
      api<{ items: MasterItem[]; last_sync: string | null; mode?: string; simulator_enabled?: boolean }>("/api/mes/products"),
      api<{ items: MasterItem[]; last_sync: string | null; mode?: string; simulator_enabled?: boolean }>("/api/mes/stations"),
    ]);
    data.master.products = products.items;
    data.master.stations = stations.items;
    data.master.productsSync = products.last_sync;
    data.master.stationsSync = stations.last_sync;
    data.master.mode = products.mode || "simulator";
    data.master.simulatorEnabled = products.simulator_enabled !== false;
  } catch (error) {
    // 后台刷新（主服务端下发了新数据）失败不出声：下一次刷新会再试
    if (!silent) toast((error as Error).message, "error");
  }
}

export async function loadStationSettings(): Promise<StationSettings> {
  const settings = await api<StationSettings>("/api/settings");
  data.settings = settings;
  return settings;
}

export async function loadFirmware(silent = false) {
  try {
    data.firmware = await api<FirmwareItem[]>("/api/firmware");
  } catch (error) {
    if (!silent) toast((error as Error).message, "error");
  }
  // 部件名单与引用数跟着固件仓一起刷；失败保留当前值（初值 = 种子默认），不弹窗打断页面
  try {
    const components = await api<{ components: string[]; usage: Record<string, number> }>("/api/firmware/components");
    data.firmwareComponents = components.components?.length ? components.components : [...FIRMWARE_COMPONENTS];
    data.componentUsage = components.usage || {};
  } catch {
    /* 名单拉不到就沿用上一份（或种子默认），固件列表本身不受影响 */
  }
}

/** 烧录通道：固件烧录页/烧录台/流程编辑器共用；失败静默置空（页面会给可读提示）。 */
export async function loadFlasherProfiles(silent = true) {
  try {
    data.flashProfiles = await api<FlasherProfiles>("/api/flasher/profiles");
  } catch (error) {
    data.flashProfiles = null;
    if (!silent) toast((error as Error).message, "error");
  }
}
