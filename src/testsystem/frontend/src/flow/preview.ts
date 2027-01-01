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

/** 与 previewRunTestNodes 同一过滤规则，额外返回每个测试项的稳定展开路径（v2 item_id 即该路径）。 */
export function previewRunTestEntries(
  definition: FlowDefinition | any,
  controls?: Array<{ type?: string; path?: string; details?: { branch?: string } | null }> | null,
): Array<{ node: FlowNode; path: string }> {
  const untakenPrefixes: string[] = [];
  for (const c of controls || []) {
    if (!c || c.type !== "condition" || !c.path) continue;
    const branch = c.details?.branch;
    if (branch === "then" || branch === "else") {
      untakenPrefixes.push(`${c.path}.${branch === "then" ? "else" : "then"}/`);
    }
  }
  const entries: Array<{ node: FlowNode; path: string }> = [];
  const subflows = definition?.subflows || {};
  function collect(nodes: FlowNode[] | undefined, seqPath: string, visited = new Set<string>()) {
    for (const node of nodes || []) {
      const type = node.type || "test";
      const nodePath = `${seqPath}/${node.id}`;
      if (type === "test") {
        entries.push({ node, path: nodePath });
      } else if (type === "condition") {
        collect(node.then, `${nodePath}.then`, visited);
        collect(node.else, `${nodePath}.else`, visited);
      } else if (type === "parallel") {
        for (const branch of node.branches || []) collect(branch.steps, `${nodePath}.${branch.id}`, visited);
      } else if (type === "loop") {
        collect(node.steps, `${nodePath}[1]`, visited);
      } else if (type === "subflow" && node.subflow && subflows[node.subflow] && !visited.has(node.subflow)) {
        const nextVisited = new Set(visited).add(node.subflow);
        collect(subflows[node.subflow].steps, `${nodePath}<${node.subflow}>`, nextVisited);
      }
    }
  }
  collect(definition?.steps, "root");
  return entries.filter((entry) => !untakenPrefixes.some((prefix) => entry.path.startsWith(prefix)));
}

/** 运行态生产页预览：在 previewTestNodes 基础上剔除「已判定完成的条件节点中未走分支」下的测试节点，
 *  避免原生 condition 分支跳过项在明细表残留英文 PENDING 行；正在执行或尚未判定分支的节点全部保留。 */
export function previewRunTestNodes(
  definition: FlowDefinition | any,
  controls?: Array<{ type?: string; path?: string; details?: { branch?: string } | null }> | null,
): FlowNode[] {
  return previewRunTestEntries(definition, controls).map((entry) => entry.node);
}
