/**
 * 图形流程编辑器的数据模型层：节点/动作的工厂函数与不可变路径更新工具。
 *
 * 所有编辑操作返回新对象（setAt 沿路径逐层浅拷贝），赋回响应式草稿即可触发重渲染；
 * Path 为从流程定义根到目标值的下标/键序列（如 ["steps", 0, "then", 1]）。
 */
import type { Action, FlowDefinition, FlowNode, NodeType, Path } from "./types";

/** 深拷贝（JSON 往返，流程定义均为纯数据）。 */
export function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

/** 生成节点/分支 ID：前缀 + 时间戳 + 随机段，保证同页多次创建不冲突。 */
export function createId(prefix: string): string {
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
}

/** 各动作类型的默认参数（与 app.js 的 defaultAction 保持一致）。 */
export function createAction(type: string, protocol?: string): Action {
  // carvera 步骤的 execute 默认“查询机器状态”，而不是 Modbus 读寄存器（与 app.js defaultActionFor 一致）
  if (type === "execute" && protocol === "carvera") {
    return clone({ type, operation: "status", params: {}, save_as: "result" });
  }
  const defaults: Record<string, Action> = {
    request: { type, data: "AT+SELFTEST?", save_as: "response" },
    send: { type, data: "AT+START\r\n" },
    receive: { type, save_as: "response", timeout_ms: 1000, size: 4096 },
    execute: { type, operation: "read_holding_registers", params: { address: 0, count: 1 }, save_as: "result" },
    set: { type, variable: "expected_value", value: "PASS" },
    // 文本提数：从最近一次应答里取第一个数字（圆括号里的内容）存进变量
    extract: { type, source: "${last_response}", pattern: "([\\d.]+)", variable: "value" },
    assert: { type, actual: "${response}", operator: "equals", expected: "PASS" },
    sleep: { type, duration_ms: 500 },
    flash: { type, firmware: "", target: "", save_as: "flash_result", options: { erase: true, verify: true, reset: true, timeout_ms: 60000 } },
    print: { type, value: "${last_response}", label: "" },
    // 人工确认：默认不设超时（一直等员工点确认）；timeout_ms 留空即不限制
    confirm: { type, message: "" },
    // 人工输入数值：存进 manual_value 变量；需要直接下发时再配 send_data（支持 ${} 引用变量）
    input: { type, message: "", variable: "manual_value" },
  };
  return clone(defaults[type] || defaults.request);
}

/** 按节点类型创建带合理默认内容的节点（拖入画布时调用）。 */
export function createNode(type: NodeType): FlowNode {
  const base = { id: createId(type), name: `新${type === "test" ? "测试项" : "控制节点"}`, type, on_fail: "stop" as const };
  if (type === "test") {
    return { ...base, name: "新测试项", protocol: "simulator", timeout_ms: 5000, retries: 0, actions: [createAction("request"), createAction("assert")] };
  }
  if (type === "condition") {
    return { ...base, name: "条件判断", condition: { actual: "${response}", operator: "equals", expected: "PASS" }, then: [createNode("test")], else: [] };
  }
  if (type === "parallel") {
    return {
      ...base,
      name: "并行执行",
      max_workers: 2,
      branches: [
        { id: createId("branch_a"), name: "分支 A", steps: [createNode("test")] },
        { id: createId("branch_b"), name: "分支 B", steps: [createNode("test")] },
      ],
    } as FlowNode;
  }
  if (type === "loop") {
    return { ...base, name: "计数循环", mode: "count", count: 2, max_iterations: 20, break_on_fail: true, steps: [createNode("test")] };
  }
  return { ...base, name: "调用子流程", subflow: "self_check", inputs: {} };
}

/** 空白 v2 控制流流程（新建流程时的初始定义）。 */
export function emptyDefinition(): FlowDefinition {
  return {
    schema_version: 2,
    name: "新产品控制流程",
    product_model: "NEW-MODEL",
    station_code: "",
    variables: {},
    steps: [createNode("test")],
    subflows: {},
  };
}

/** 规范化外部传入的定义：补 schema_version/variables/subflows 与节点默认字段。 */
export function normalizeDefinition(input: FlowDefinition): FlowDefinition {
  const next = clone(input || emptyDefinition());
  next.schema_version = 2;
  next.variables ||= {};
  next.subflows ||= {};
  next.steps = (next.steps || []).map((node) => ({ ...node, on_fail: node.on_fail || "stop", type: node.type || "test" }));
  return next;
}

/** 按路径取值；路径中途遇到 null/undefined（节点已删除、分支不存在）时抛错，调用方可据此校验路径。 */
export function getAt<T>(root: unknown, path: Path): T {
  let value: unknown = root;
  for (const key of path) {
    if (value === null || value === undefined) throw new Error(`路径不存在：${path.join(".")}`);
    value = (value as Record<string | number, unknown>)[key];
  }
  if (value === undefined) throw new Error(`路径不存在：${path.join(".")}`);
  return value as T;
}

/** 按路径不可变更新：沿路径逐层浅拷贝，叶子用 updater 计算新值。 */
export function setAt(root: unknown, path: Path, updater: (value: unknown) => unknown): unknown {
  if (!path.length) return updater(root);
  const [key, ...rest] = path;
  const source = root as Record<string | number, unknown>;
  const next = (Array.isArray(source) ? [...source] : { ...source }) as Record<string | number, unknown>;
  next[key] = setAt(source[key], rest, updater);
  return next;
}

/** 更新指定路径的节点（updater 收到节点副本，返回值整体替换）。 */
export function updateNode(definition: FlowDefinition, path: Path, updater: (node: FlowNode) => FlowNode): FlowDefinition {
  return setAt(definition, path, (node) => updater(clone(node as FlowNode))) as FlowDefinition;
}

/** 在指定序列的 index 处插入节点。 */
export function insertNode(definition: FlowDefinition, sequencePath: Path, index: number, node: FlowNode): FlowDefinition {
  return setAt(definition, sequencePath, (value) => {
    const sequence = [...(value as FlowNode[])];
    sequence.splice(index, 0, node);
    return sequence;
  }) as FlowDefinition;
}

/** 删除路径末端节点（路径最后一段为序列下标）。 */
export function removeNode(definition: FlowDefinition, path: Path): FlowDefinition {
  const sequencePath = path.slice(0, -1);
  const index = Number(path[path.length - 1]);
  return setAt(definition, sequencePath, (value) => {
    const sequence = [...(value as FlowNode[])];
    sequence.splice(index, 1);
    return sequence;
  }) as FlowDefinition;
}

/** 按新顺序重排序列（拖拽排序后回写）。 */
export function reorderSequence(definition: FlowDefinition, sequencePath: Path, order: number[]): FlowDefinition {
  return setAt(definition, sequencePath, (value) => {
    const sequence = value as FlowNode[];
    return order.map((index) => sequence[index]);
  }) as FlowDefinition;
}

/** 路径 → 字符串键（列表 key / 选中态标识）。 */
export function pathKey(path: Path): string {
  return path.join(".");
}

/** 路径 → DOM id。 */
export function pathId(path: Path): string {
  return `node-${path.join("-")}`;
}

/** 当前编辑的流程（主流程或某个子流程）的 steps 路径。 */
export function currentStepsPath(currentFlow: string): Path {
  return currentFlow === "main" ? ["steps"] : ["subflows", currentFlow, "steps"];
}

/** 查找对某个子流程的全部引用位置（删除子流程前提示影响面）。 */
export function findSubflowReferences(definition: FlowDefinition, target: string): string[] {
  const references: string[] = [];
  function visit(nodes: FlowNode[], owner: string) {
    for (const node of nodes || []) {
      if (node.type === "subflow" && node.subflow === target) references.push(`${owner}/${node.id}`);
      if (node.type === "condition") {
        visit(node.then || [], `${owner}/${node.id}.then`);
        visit(node.else || [], `${owner}/${node.id}.else`);
      } else if (node.type === "parallel") {
        (node.branches || []).forEach((branch) => visit(branch.steps, `${owner}/${node.id}.${branch.id}`));
      } else if (node.type === "loop") {
        visit(node.steps || [], `${owner}/${node.id}`);
      }
    }
  }
  visit(definition.steps, "main");
  for (const [id, subflow] of Object.entries(definition.subflows)) visit(subflow.steps, id);
  return references;
}

/* ---------- 步骤列表编辑器的不可变操作（替代旧 flow-model.js，语义一致） ---------- */

import type { FlowDefinition as Def } from "./types";

function checkIndex(value: number, length: number, allowEnd = false): void {
  const maximum = allowEnd ? length : length - 1;
  if (!Number.isInteger(value) || value < 0 || value > maximum) {
    throw new RangeError(`Index ${value} is outside 0..${maximum}`);
  }
}

/** 在 index 处插入测试项（缺省追加到末尾），返回新草稿。 */
export function insertStep(draft: Def, step: FlowNode, index?: number): Def {
  const next = clone(draft);
  next.steps ||= [];
  const target = index ?? next.steps.length;
  checkIndex(target, next.steps.length, true);
  next.steps.splice(target, 0, clone(step));
  return next;
}

/** 移动测试项：target 为“插入点”下标（允许等于 length 表示移到末尾）；先删后插时落点需 -1 修正。 */
export function moveStep(draft: Def, source: number, target: number): Def {
  const next = clone(draft);
  checkIndex(source, next.steps.length);
  checkIndex(target, next.steps.length, true);
  const [step] = next.steps.splice(source, 1);
  const adjusted = source < target ? target - 1 : target;
  next.steps.splice(adjusted, 0, step);
  return next;
}

/** 在指定测试项的 actionIndex 处插入动作（缺省追加），返回新草稿。 */
export function insertAction(draft: Def, stepIndex: number, action: Action, actionIndex?: number): Def {
  const next = clone(draft);
  checkIndex(stepIndex, next.steps.length);
  const actions = (next.steps[stepIndex].actions ||= []);
  const target = actionIndex ?? actions.length;
  checkIndex(target, actions.length, true);
  actions.splice(target, 0, clone(action));
  return next;
}

/** 移动动作（支持跨测试项）；同测试项内后移时落点同样需要做 -1 修正。 */
export function moveAction(draft: Def, sourceStep: number, sourceAction: number, targetStep: number, targetAction: number): Def {
  const next = clone(draft);
  checkIndex(sourceStep, next.steps.length);
  checkIndex(targetStep, next.steps.length);
  const sourceActions = next.steps[sourceStep].actions!;
  checkIndex(sourceAction, sourceActions.length);
  const targetLength = next.steps[targetStep].actions!.length;
  checkIndex(targetAction, targetLength, true);
  const [action] = sourceActions.splice(sourceAction, 1);
  const adjusted = sourceStep === targetStep && sourceAction < targetAction ? targetAction - 1 : targetAction;
  next.steps[targetStep].actions!.splice(adjusted, 0, action);
  return next;
}

/** 删除指定测试项，返回新草稿。 */
export function removeStep(draft: Def, index: number): Def {
  const next = clone(draft);
  checkIndex(index, next.steps.length);
  next.steps.splice(index, 1);
  return next;
}

/** 删除指定测试项中的动作，返回新草稿。 */
export function removeAction(draft: Def, stepIndex: number, actionIndex: number): Def {
  const next = clone(draft);
  checkIndex(stepIndex, next.steps.length);
  checkIndex(actionIndex, next.steps[stepIndex].actions!.length);
  next.steps[stepIndex].actions!.splice(actionIndex, 1);
  return next;
}
