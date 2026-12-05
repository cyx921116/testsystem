/**
 * 通讯项共享状态：流程编辑器按名字选用通讯项（同一协议类型可以建多份配置，如两个串口）。
 * commItems 为摘要列表（GET /api/comm-items，不含原始配置）；
 * commItemCreator 为全局“新建通讯项”弹窗，通讯配置页和流程编辑器都能打开。
 */
import { reactive } from "vue";
import { api } from "../lib/api";
import type { CommItem, ProtocolInfo } from "../lib/types";
import { toast } from "./toast";

export const commItems = reactive({
  items: [] as CommItem[],
  /** 是否已成功加载过：加载前不把“找不到通讯项”提示成“已被删除”。 */
  loaded: false,
});

/** 拉取通讯项摘要；失败时提示并保留旧列表。 */
export async function loadCommItems(): Promise<CommItem[]> {
  try {
    commItems.items = await api<CommItem[]>("/api/comm-items");
    commItems.loaded = true;
  } catch (error) {
    toast((error as Error).message, "error");
  }
  return commItems.items;
}

/** 某个协议类型下的通讯项（内置项在前，其后为自定义项）。 */
export function commItemsFor(protocol: string): CommItem[] {
  return commItems.items.filter((item) => item.protocol === protocol);
}

export const commItemCreator = reactive({
  open: false,
  protocol: "serial",
  onCreated: null as ((item: ProtocolInfo) => void) | null,
});

/** 打开“新建通讯项”弹窗；protocol 为预选的协议类型，onCreated 在创建成功后回调（如自动选进当前测试项）。 */
export function openCommItemCreator(options: { protocol?: string; onCreated?: (item: ProtocolInfo) => void } = {}) {
  commItemCreator.protocol = options.protocol || commItemCreator.protocol || "serial";
  commItemCreator.onCreated = options.onCreated || null;
  commItemCreator.open = true;
}
