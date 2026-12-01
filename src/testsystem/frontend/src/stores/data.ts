/**
 * 共享数据缓存：流程列表、主数据（产品/工站）、固件仓、工位策略；
 * reportsVersion 作为报告列表的刷新信号（执行台完成测试时自增）。
 */
import { reactive } from "vue";
import { api } from "../lib/api";
import type { FirmwareItem, MasterItem, ScriptInfo, StationSettings } from "../lib/types";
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
  },
  settings: null as StationSettings | null,
  firmware: [] as FirmwareItem[],
  /** 运行完成时递增，报告中心监听后自动刷新列表。 */
  reportsVersion: 0,
});

export async function loadScripts() {
  data.scripts = await api<ScriptInfo[]>("/api/scripts");
}

export async function loadMasterData() {
  try {
    const [products, stations] = await Promise.all([
      api<{ items: MasterItem[]; last_sync: string | null; mode?: string }>("/api/mes/products"),
      api<{ items: MasterItem[]; last_sync: string | null; mode?: string }>("/api/mes/stations"),
    ]);
    data.master.products = products.items;
    data.master.stations = stations.items;
    data.master.productsSync = products.last_sync;
    data.master.stationsSync = stations.last_sync;
    data.master.mode = products.mode || "simulator";
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

export async function loadStationSettings(): Promise<StationSettings> {
  const settings = await api<StationSettings>("/api/settings");
  data.settings = settings;
  return settings;
}

export async function loadFirmware() {
  try {
    data.firmware = await api<FirmwareItem[]>("/api/firmware");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}
