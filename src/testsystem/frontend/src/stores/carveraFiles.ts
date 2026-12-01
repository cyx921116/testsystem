/**
 * Carvera 工作站文件浏览：目录列表缓存与导航状态，
 * 供手动控制页“从工作站选择文件”与文件下拉组件共用。
 */
import { reactive } from "vue";
import { api } from "../lib/api";
import type { CarveraFileEntry } from "../lib/types";
import { toast } from "./toast";

/**
 * Carvera 设备文件下拉：所有带 picker 的文件参数输入框共用一个 datalist，
 * 聚焦时按当前路径的目录部分加载设备文件列表（选中目录后再次聚焦可逐级进入）。
 */
export const carveraFiles = reactive({
  entries: [] as CarveraFileEntry[],
});

let lastError = "";

export async function loadCarveraFileOptions(mode: "file" | "dir" | "any", current: string) {
  const fallback = mode === "dir" ? "/sd" : "/sd/gcodes";
  const base = current.includes("/") ? current.slice(0, current.lastIndexOf("/")) || "/sd" : fallback;
  try {
    const data = await api<{ entries: CarveraFileEntry[] }>(`/api/protocols/carvera/files?path=${encodeURIComponent(base)}`);
    carveraFiles.entries = (data.entries || []).filter((entry) => (mode === "dir" ? entry.directory : true));
    lastError = "";
  } catch (error) {
    carveraFiles.entries = [];
    const message = (error as Error).message;
    if (lastError !== message) {
      lastError = message;
      toast(`设备文件列表加载失败：${message}`, "error");
    }
  }
}
