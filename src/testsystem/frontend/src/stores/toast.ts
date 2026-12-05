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

/** 弹一条提示；同一条提示还在屏幕上时不重复堆叠（返回这条提示的 id）。 */
export function toast(message: string, type: "" | "success" | "error" = ""): number {
  const existing = toasts.find((item) => item.message === message && item.type === type);
  if (existing) return existing.id;
  const id = nextId++;
  toasts.push({ id, message, type });
  setTimeout(() => {
    const index = toasts.findIndex((item) => item.id === id);
    if (index >= 0) toasts.splice(index, 1);
  }, 4200);
  return id;
}

/** 同一个原因（key）在冷却期内只提示一次。
 *
 * 给轮询类请求用：服务掉线时每 1.5 秒重试一次，不加去重就会不停地往上堆提示。
 */
const lastShown = new Map<string, number>();
const COOLDOWN_MS = 8000;

export function toastOnce(key: string, message: string, type: "" | "success" | "error" = ""): number | null {
  const now = Date.now();
  if (now < (lastShown.get(key) ?? 0) + COOLDOWN_MS) return null;
  lastShown.set(key, now);
  return toast(message, type);
}

/** 某个原因恢复了（服务重新连上）：清掉冷却记录，下次再出问题时可以马上提示。 */
export function clearToastKey(key: string) {
  lastShown.delete(key);
}
