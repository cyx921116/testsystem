/**
 * 把流程定义转换为 Vue Flow 的节点与边：
 * 顺序节点纵向相连；条件节点引出 TRUE/FALSE 两条边；并行节点经各分支到汇合点（join）；
 * 循环体回边指向自身。最后交给 dagre 做层次自动布局（TB 方向）。
 */
import dagre from "@dagrejs/dagre";
import type { Edge, Node } from "@vue-flow/core";
import { currentStepsPath, getAt, pathId } from "./model";
import type { FlowDefinition, FlowNode, Path } from "./types";

export interface PilotNodeData extends Record<string, unknown> {
  kind: "flow" | "join";
  ast?: FlowNode;
  path?: Path;
  sequencePath?: Path;
  index?: number;
}

export type PilotRfNode = Node<PilotNodeData>;

export interface GraphResult {
  nodes: PilotRfNode[];
  edges: Edge[];
}

const dimensions = { width: 250, height: 140 };

export function buildGraph(definition: FlowDefinition, currentFlow: string): GraphResult {
  const nodes: PilotRfNode[] = [];
  const edges: Edge[] = [];

  function connect(source: string, target: string, label?: string) {
    edges.push({ id: `edge-${edges.length}-${source}-${target}`, source, target, label, animated: false, type: "smoothstep" });
  }

  function sequence(sequenceNodes: FlowNode[], sequencePath: Path): { entry?: string; exits: string[] } {
    let entry: string | undefined;
    let previous: string[] = [];
    sequenceNodes.forEach((ast, index) => {
      const path = [...sequencePath, index];
      const id = pathId(path);
      nodes.push({ id, type: "pilot", position: { x: 0, y: 0 }, data: { kind: "flow", ast, path, sequencePath, index } });
      const built = expand(ast, path, id);
      if (!entry) entry = built.entry;
      previous.forEach((source) => connect(source, built.entry));
      previous = built.exits;
    });
    return { entry, exits: previous };
  }

  function expand(ast: FlowNode, path: Path, id: string): { entry: string; exits: string[] } {
    if (ast.type === "condition") {
      const thenFlow = sequence(ast.then || [], [...path, "then"]);
      const elseFlow = sequence(ast.else || [], [...path, "else"]);
      if (thenFlow.entry) connect(id, thenFlow.entry, "TRUE");
      if (elseFlow.entry) connect(id, elseFlow.entry, "FALSE");
      return { entry: id, exits: [...(thenFlow.entry ? thenFlow.exits : [id]), ...(elseFlow.entry ? elseFlow.exits : [id])] };
    }
    if (ast.type === "parallel") {
      const joinId = `${id}-join`;
      nodes.push({ id: joinId, type: "pilot", position: { x: 0, y: 0 }, data: { kind: "join" } });
      (ast.branches || []).forEach((branch, branchIndex) => {
        const branchFlow = sequence(branch.steps, [...path, "branches", branchIndex, "steps"]);
        if (branchFlow.entry) connect(id, branchFlow.entry, branch.name);
        branchFlow.exits.forEach((exit) => connect(exit, joinId));
      });
      return { entry: id, exits: [joinId] };
    }
    if (ast.type === "loop") {
      const body = sequence(ast.steps || [], [...path, "steps"]);
      if (body.entry) connect(id, body.entry, ast.mode === "count" ? `× ${ast.count}` : "WHILE");
      body.exits.forEach((exit) => connect(exit, id, "next iteration"));
      return { entry: id, exits: [id] };
    }
    return { entry: id, exits: [id] };
  }

  sequence(getAt<FlowNode[]>(definition, currentStepsPath(currentFlow)), currentStepsPath(currentFlow));
  const graph = new dagre.graphlib.Graph();
  graph.setGraph({ rankdir: "TB", ranksep: 80, nodesep: 55, marginx: 35, marginy: 35 });
  graph.setDefaultEdgeLabel(() => ({}));
  nodes.forEach((node) => graph.setNode(node.id, {
    width: node.data?.kind === "join" ? 80 : dimensions.width,
    height: node.data?.kind === "join" ? 45 : dimensions.height,
  }));
  edges.forEach((edge) => graph.setEdge(edge.source, edge.target));
  dagre.layout(graph);
  return {
    nodes: nodes.map((node) => {
      const width = node.data?.kind === "join" ? 80 : dimensions.width;
      const height = node.data?.kind === "join" ? 45 : dimensions.height;
      const position = graph.node(node.id);
      return { ...node, position: { x: position.x - width / 2, y: position.y - height / 2 } };
    }),
    edges,
  };
}
