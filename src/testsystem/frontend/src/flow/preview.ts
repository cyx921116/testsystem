/** 流程预览工具：把嵌套的流程定义展开为扁平测试项列表。 */
import type { FlowDefinition, FlowNode } from "./types";

/** 展开流程定义中的全部测试节点（含条件/并行/循环/子流程），用于执行台预览与计数。 */
export function previewTestNodes(definition: FlowDefinition | any): FlowNode[] {
  const subflows = definition?.subflows || {};
  function collect(nodes: FlowNode[] | undefined, visited = new Set<string>()): FlowNode[] {
    return (nodes || []).flatMap((node) => {
      const type = node.type || "test";
      if (type === "test") return [node];
      if (type === "condition") return [...collect(node.then, visited), ...collect(node.else, visited)];
      if (type === "parallel") return (node.branches || []).flatMap((branch) => collect(branch.steps, visited));
      if (type === "loop") return collect(node.steps, visited);
      if (type === "subflow" && node.subflow && subflows[node.subflow] && !visited.has(node.subflow)) {
        const nextVisited = new Set(visited).add(node.subflow);
        return collect(subflows[node.subflow].steps, nextVisited);
      }
      return [];
    });
  }
  return collect(definition?.steps);
}
