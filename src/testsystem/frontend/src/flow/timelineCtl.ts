/** 时间线编辑器的共享控制器：父组件 provide，卡片/插入点 inject，避免逐层透传事件。 */
import type { InjectionKey } from "vue";
import type { FlowDefinition, FlowNode, NodeType, Path } from "./types";

export interface TimelineCtl {
  readonly draft: FlowDefinition;
  expandedKey: string | null;
  paletteKey: string | null;
  dragKey: string | null;
  simple: boolean;
  currentFlow: string;
  nodeQuery: string;
  toggle(path: Path): void;
  togglePalette(key: string): void;
  pick(type: NodeType, sequencePath: Path, index: number): void;
  remove(path: Path): void;
  move(path: Path, direction: -1 | 1): void;
  duplicate(path: Path): void;
  pasteNode(sequencePath: Path, index: number): void;
  dragStart(path: Path): void;
  dragEnd(): void;
  dropAt(sequencePath: Path, index: number): void;
  inspectorUpdate(path: Path, updater: (node: FlowNode) => FlowNode): void;
  addNested(sequencePath: Path, type: NodeType): void;
  editSubflow(id: string): void;
  updateDefinition(next: FlowDefinition): void;
}

export const timelineCtlKey: InjectionKey<TimelineCtl> = Symbol("timelineCtl");

/** 节点类型 → 时间线卡片色轨 / 图标。 */
export const typeRails: Record<NodeType, string> = {
  test: "var(--primary)",
  condition: "var(--link)",
  parallel: "var(--pass)",
  loop: "var(--accent)",
  subflow: "var(--text-2)",
};

export const typeIcons: Record<NodeType, string> = {
  test: "▸",
  condition: "⑂",
  parallel: "≡",
  loop: "⟳",
  subflow: "↪",
};