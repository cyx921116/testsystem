/** Toast 通知：右下角浮动提示，支持 success/error/info 三种色调。 */
import { reactive } from "vue";

/** 右下角浮动提示，4.2 秒后自动消失。 */
export interface ToastItem {
  id: number;
  message: string;
  type: "" | "success" | "error";
}

export const toasts = reactive<ToastItem[]>([]);
let nextId = 1;

export function toast(message: string, type: "" | "success" | "error" = "") {
  const id = nextId++;
  toasts.push({ id, message, type });
  setTimeout(() => {
    const index = toasts.findIndex((item) => item.id === id);
    if (index >= 0) toasts.splice(index, 1);
  }, 4200);
}
