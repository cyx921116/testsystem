/** 跨脚本流程剪贴板：支持复制单个执行动作（action）或整个步骤/节点（node，含全部分支与引用子任务）。 */
import { ref } from "vue";
import { toast } from "../stores/toast";
import { clone, collectNodeSubflows } from "./model";
import { actionTitle } from "./actionText";
import type { Action, FlowDefinition, FlowNode, SubflowDefinition } from "./types";

export interface FlowClipboardItem {
  kind: "action" | "node";
  action?: Action;
  node?: FlowNode;
  subflows?: Record<string, SubflowDefinition>;
  scriptName: string;
  nodeName: string;
  protocol: string;
  copiedAt: number;
}

const STORAGE_KEY = "pilot.flowClipboard.v2";
const LEGACY_KEY = "pilot.flowActionClipboard.v1";

function readStored(): FlowClipboardItem | null {
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY) || sessionStorage.getItem(LEGACY_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as FlowClipboardItem;
    if (!parsed || typeof parsed !== "object") return null;
    if (parsed.kind === "action" && parsed.action && typeof parsed.action.type === "string") return parsed;
    if (!parsed.kind && parsed.action && typeof parsed.action.type === "string") {
      return { ...(parsed as FlowClipboardItem), kind: "action" };
    }
    if (parsed.kind === "node" && parsed.node && typeof parsed.node === "object") return parsed;
    return null;
  } catch {
    return null;
  }
}

export const flowClipboard = ref<FlowClipboardItem | null>(readStored());

function persist(item: FlowClipboardItem | null) {
  try {
    if (item) sessionStorage.setItem(STORAGE_KEY, JSON.stringify(item));
    else sessionStorage.removeItem(STORAGE_KEY);
    sessionStorage.removeItem(LEGACY_KEY);
  } catch {
    /* 存储失败时保留在内存里，本页会话照样可用 */
  }
}

export function copyActionToClipboard(
  action: Action,
  source: { scriptName?: string; nodeName?: string; protocol?: string },
): void {
  const item: FlowClipboardItem = {
    kind: "action",
    action: clone(action),
    scriptName: source.scriptName || "当前脚本",
    nodeName: source.nodeName || "未命名测试项",
    protocol: source.protocol || "",
    copiedAt: Date.now(),
  };
  flowClipboard.value = item;
  persist(item);
  toast(`已复制动作「${actionTitle(action)}」，打开目标脚本后点「粘贴动作」即可插入`, "success");
}

export function copyNodeToClipboard(
  node: FlowNode,
  source: { scriptName?: string; definition: FlowDefinition },
): void {
  const isTest = !node.type || node.type === "test";
  const actionCount = (node.actions || []).length;
  const item: FlowClipboardItem = {
    kind: "node",
    node: clone(node),
    subflows: collectNodeSubflows(node, source.definition?.subflows),
    scriptName: source.scriptName || source.definition?.name || "当前脚本",
    nodeName: node.name || (isTest ? "未命名测试项" : "未命名节点"),
    protocol: node.protocol || "",
    copiedAt: Date.now(),
  };
  flowClipboard.value = item;
  persist(item);
  toast(
    isTest
      ? `已复制整个步骤/测试节点「${item.nodeName}」（含协议配置与 ${actionCount} 个动作），打开目标脚本后点「粘贴步骤/节点」即可插入`
      : `已复制整个节点「${item.nodeName}」（含分支与配置），打开目标脚本后点「粘贴步骤/节点」或按 Ctrl+V 即可插入`,
    "success",
  );
}

/** 取出一份动作剪贴板内容的深拷贝（非 action 类型返回 null）。 */
export function takeClipboardAction(): Action | null {
  const item = flowClipboard.value;
  return item?.kind === "action" && item.action ? clone(item.action) : null;
}

export function clearFlowClipboard(): void {
  flowClipboard.value = null;
  persist(null);
}
