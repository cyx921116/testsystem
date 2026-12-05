/**
 * 全局弹窗状态：报告详情、修改密码、本地文件选择器；
 * 弹窗组件常驻 App.vue，各页面通过这里的状态触发打开。
 */
import { reactive } from "vue";
import type { LocalFileListing } from "../lib/types";

/** 全局弹窗状态：报告详情、修改密码、工作站文件浏览。 */
export const modals = reactive({
  reportId: null as string | null,
  passwordOpen: false,
});

/** 当前打开着的弹窗（按打开顺序，后开的在后面）：AppModal 用它判断 Escape 该关哪一个。 */
export const modalStack: symbol[] = [];

export function openReport(reportId: string) {
  modals.reportId = reportId;
}

export function closeReport() {
  modals.reportId = null;
}

/** 工作站文件浏览弹窗：mode=open 选择文件，mode=save 选择保存文件夹并确认文件名。 */
export const localFilePicker = reactive({
  open: false,
  mode: "open" as "open" | "save",
  current: "",
  fileName: "",
  data: null as LocalFileListing | null,
  onPick: null as ((path: string) => void) | null,
});

export function openLocalFilePicker(options: { mode?: "open" | "save"; current?: string; fileName?: string; onPick: (path: string) => void }) {
  localFilePicker.mode = options.mode || "open";
  localFilePicker.current = options.current || "";
  localFilePicker.fileName = options.fileName || "";
  localFilePicker.onPick = options.onPick;
  localFilePicker.open = true;
}

export function closeLocalFilePicker() {
  localFilePicker.open = false;
  localFilePicker.onPick = null;
}

/** 取路径的目录部分（同时兼容 \\ 与 / 分隔符）；盘符根目录的上一级是空串（盘符列表）。 */
export function parentDirOf(path: string): string {
  const text = String(path || "").trim();
  // 盘符根目录（C:\ 或 C:/）：再上一级就是盘符列表
  if (/^[a-zA-Z]:[\\/]*$/.test(text)) return "";
  const index = Math.max(text.lastIndexOf("\\"), text.lastIndexOf("/"));
  if (index <= 0) return "";
  const parent = text.slice(0, index);
  // “C:\folder”的上一级是盘符本身 C:\（不是空串——那代表盘符列表）
  if (/^[a-zA-Z]:$/.test(parent)) return `${parent}\\`;
  return parent;
}
