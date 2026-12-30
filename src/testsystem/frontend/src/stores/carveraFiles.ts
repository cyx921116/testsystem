/**
 * Carvera 工作站文件浏览：目录列表缓存与导航状态，
 * 供手动控制页“从工作站选择文件”与文件下拉组件共用。
 */
import { reactive } from "vue";
import { api } from "../lib/api";
import type { CarveraFileEntry } from "../lib/types";
import { toast } from "./toast";
import { LatestRequestGate } from "../lib/requestGate";

/**
 * Carvera 设备文件下拉：所有带 picker 的文件参数输入框共用一个 datalist，
 * 聚焦时按当前路径的目录部分加载设备文件列表。
 * file 模式只给文件候选（目录不当文件结果给出）；dir 模式只给目录；any 模式两者都列。
 */
export const carveraFiles = reactive({
  entries: [] as CarveraFileEntry[],
});

let lastError = "";
const loadGate = new LatestRequestGate();

async function fetchEntries(path: string): Promise<CarveraFileEntry[]> {
  const data = await api<{ entries: CarveraFileEntry[] }>(`/api/protocols/carvera/files?path=${encodeURIComponent(path)}`);
  return data.entries || [];
}

export async function loadCarveraFileOptions(mode: "file" | "dir" | "any", current: string) {
  const seq = loadGate.next();
  const fallback = mode === "dir" ? "/sd" : "/sd/gcodes";
  const parent = current.includes("/") ? current.slice(0, current.lastIndexOf("/")) || "/sd" : fallback;
  try {
    let entries: CarveraFileEntry[];
    if (mode === "dir" && current.startsWith("/")) {
      // 目录模式下当前值本身就是目录：先列出它本身（选中后再次聚焦可逐级下钻），不是目录再回退到父级
      try {
        entries = await fetchEntries(current);
      } catch {
        if (!loadGate.isCurrent(seq)) return;
        entries = await fetchEntries(parent);
      }
    } else {
      entries = await fetchEntries(parent);
    }
    if (!loadGate.isCurrent(seq)) return;
    carveraFiles.entries = mode === "dir"
      ? entries.filter((entry) => entry.directory)
      : mode === "file"
        ? entries.filter((entry) => !entry.directory)
        : entries;
    lastError = "";
  } catch (error) {
    if (!loadGate.isCurrent(seq)) return;
    carveraFiles.entries = [];
    const message = (error as Error).message;
    if (lastError !== message) {
      lastError = message;
      toast(`设备文件列表加载失败：${message}`, "error");
    }
  }
}
