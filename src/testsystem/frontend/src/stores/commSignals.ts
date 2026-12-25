/**
 * 通讯项的设备信号目录缓存：流程编排（读取设备信号动作、变量下拉）与通讯配置页共用。
 * 目录按通讯项名字缓存；通讯配置保存后调用 invalidateCommSignals 让它重新拉取。
 */
import { reactive } from "vue";
import { api } from "../lib/api";
import type { SignalInfo } from "../lib/types";
import { hubMode } from "./hubMode";

export const commSignals = reactive({
  /** 通讯项名字 → 信号目录（内置 + 自定义）。 */
  catalogs: {} as Record<string, SignalInfo[]>,
  /** 通讯项名字 → 是否正在加载。 */
  loading: {} as Record<string, boolean>,
  /** 通讯项名字 → 最近一次加载失败的原因。 */
  errors: {} as Record<string, string>,
});

type SignalResponse = { name: string; protocol: string; items: SignalInfo[] };

const inflight = new Map<string, Promise<SignalInfo[]>>();

/** 拉取一个通讯项的完整信号目录；同一通讯项并发请求只发一次。失败时抛错，由调用方决定怎么提示。 */
export async function loadCommSignals(name: string, force = false): Promise<SignalInfo[]> {
  if (!name) return [];
  // 信号点表随各终端本机的通讯配置维护，Hub 控制台没有 /signals 点表接口：不请求终端专属接口、不报错
  if (hubMode.enabled) return commSignals.catalogs[name] || [];
  if (!force && commSignals.catalogs[name]) return commSignals.catalogs[name];
  const running = inflight.get(name);
  if (running) return running;
  commSignals.loading[name] = true;
  const task = (async () => {
    try {
      const data = await api<SignalResponse>(`/api/comm-items/${encodeURIComponent(name)}/signals`);
      commSignals.catalogs[name] = data.items || [];
      commSignals.errors[name] = "";
      return commSignals.catalogs[name];
    } catch (error) {
      commSignals.errors[name] = (error as Error).message;
      throw error;
    } finally {
      commSignals.loading[name] = false;
      inflight.delete(name);
    }
  })();
  inflight.set(name, task);
  return task;
}

/** 已缓存的信号目录（未加载时为空数组，不触发请求）。 */
export function signalsOf(name: string): SignalInfo[] {
  return (name && commSignals.catalogs[name]) || [];
}

/** 取一个信号的展示名（找不到时退回键名）。 */
export function signalLabel(name: string, key: string): string {
  return signalsOf(name).find((item) => item.key === key)?.label || key;
}

/** 让某个通讯项（不传则全部）的目录缓存失效，下次使用时重新拉取。 */
export function invalidateCommSignals(name?: string) {
  if (name) {
    delete commSignals.catalogs[name];
    delete commSignals.errors[name];
    return;
  }
  Object.keys(commSignals.catalogs).forEach((key) => delete commSignals.catalogs[key]);
  Object.keys(commSignals.errors).forEach((key) => delete commSignals.errors[key]);
}
