/**
 * 图形流程编辑器的数据模型层：节点/动作的工厂函数与不可变路径更新工具。
 *
 * 所有编辑操作返回新对象（setAt 沿路径逐层浅拷贝），赋回响应式草稿即可触发重渲染；
 * Path 为从流程定义根到目标值的下标/键序列（如 ["steps", 0, "then", 1]）。
 */
import { carveraParamSpecs, sad350Operations } from "../lib/constants";
import type { Action, FlowDefinition, FlowNode, NodeType, Path, SubflowDefinition } from "./types";

/** 深拷贝（JSON 往返，流程定义均为纯数据）。 */
export function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

/** 生成节点/分支 ID：前缀 + 时间戳 + 随机段，保证同页多次创建不冲突。 */
export function createId(prefix: string): string {
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
}

/** execute 切换操作或新建动作时写入的默认参数：枚举与布尔默认值必须落进 params，
 *  否则下拉框显示 option[0] / boolDefault、后端却收到缺省值（如 jog 缺 axis、goto 缺 target）。 */
export function defaultExecuteParams(operation: string, protocol?: string): Record<string, any> {
  if (protocol === "carvera") {
    const params: Record<string, any> = {};
    for (const spec of carveraParamSpecs[operation] || []) {
      if (spec.bool) params[spec.key] = Boolean(spec.boolDefault);
      else if (spec.options) params[spec.key] = spec.options[0].value;
    }
    return params;
  }
  if (protocol === "jlink") {
    if (operation === "read_memory") return { address: 0, size: 4 };
    if (operation === "write_memory") return { address: 0, data: [0] };
    if (operation === "read_register") return { register: 0 };
    if (operation === "write_register") return { register: 0, value: 0 };
    return {};
  }
  if (protocol === "modbus") {
    if (sad350Operations[operation]) return {};
    if (operation === "write_register" || operation === "write_coil") return { address: 0, value: 0 };
    return { address: 0, count: 1 };
  }
  return {};
}

/** 各动作类型的默认参数（与 app.js 的 defaultAction 保持一致）。 */
export function createAction(type: string, protocol?: string): Action {
  // execute 默认操作必须属于当前协议：J-Link 不能用 Modbus 的 read_holding_registers
  if (type === "execute" && protocol === "jlink") {
    return clone({ type, operation: "read_memory", params: defaultExecuteParams("read_memory", protocol), save_as: "result" });
  }
  if (type === "execute" && protocol === "carvera") {
    return clone({ type, operation: "status", params: defaultExecuteParams("status", protocol), save_as: "result" });
  }
  const defaults: Record<string, Action> = {
    request: { type, data: "AT+SELFTEST?", save_as: "response" },
    send: { type, data: "AT+START\r\n" },
    receive: { type, save_as: "response", timeout_ms: 1000, size: 4096 },
    execute: { type, operation: "read_holding_registers", params: { address: 0, count: 1 }, save_as: "result" },
    // 读取设备信号：先空着，编辑器里按通讯项的目录勾选；执行时写入 ${signals.键名}
    read_signals: { type, signals: [] },
    set: { type, variable: "expected_value", value: "PASS" },
    foreach: { type: "foreach", items: [0, 50, 100], variable: "item", actions: [{ type: "set", variable: "loop_item", value: "${item}" }] },
    manual_jog: { type: "manual_jog", message: "请手动点动调整工装/光栅位置，完成后点【完成调整，继续测试】", axes: ["X", "Y", "Z"], step: 1, feed: 600, grating_comm: "" },
    // 计算表达式：把变量代入纯数学算式（abs/min/max/round/sqrt 与 + - * /）算出结果存进变量
    calc: { type, variable: "calc_result", expression: "abs(${a} - ${b})" },
    // 文本提数：从最近一次应答里取第一个数字（圆括号里的内容）存进变量
    extract: { type, source: "${last_response}", pattern: "([\\d.]+)", variable: "value" },
    // 探针地址分配：按 SN 的 R 后 7 位（批次非零位+序列去一零）推导候选，从台账挑不与其它 SN 重复的地址写入变量
    probe_alloc: { type, source: "${sn}", variable: "wp_code", save_as: "wp_alloc" },
    assert: { type, actual: "${response}", operator: "equals", expected: "PASS" },
    sleep: { type, duration_ms: 500 },
    // 烧录超时留空 = 用通道/后端配置（按固件大小自动估算），填了才按动作超时算
    flash: { type, firmware: "", target: "", save_as: "flash_result", options: { erase: true, verify: true, reset: true } },
    // 蓝牙配网：ssid 支持 ${变量}；设备留空自动扫描取信号最强的 Makera 设备，结果可断言 ${变量.ok}
    ble_provision: {
      type, ssid: "", password: "", device_name: "", device_address: "", save_as: "ble_result",
      options: { scan_timeout_ms: 10000, connect_timeout_ms: 10000, negotiate_timeout_ms: 10000, status_timeout_ms: 45000, wifi_list: false },
    },
    print: { type, value: "${last_response}", label: "" },
    // 人工确认：默认不设超时（一直等员工点确认）；timeout_ms 留空即不限制
    confirm: { type, message: "" },
    // 人工输入数值：存进 manual_value 变量；需要直接下发时再配 send_data（支持 ${} 引用变量）
    input: { type, message: "", variable: "manual_value" },
    // 摄像头实时画面：弹窗显示设备摄像头流，员工看画面后确认；host 留空自动发现，默认等 2 分钟
    camera_view: { type, message: "请观察摄像头实时画面", host: "", timeout_ms: 120000 },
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

/** 递归克隆节点并重生成节点 / 分支 ID：复制带分支的容器时，副本内部不能和原节点共用 ID。 */
export function cloneNodeWithNewIds(node: FlowNode): FlowNode {
  const copy = clone(node);
  copy.id = createId(copy.type || "test");
  if (copy.type === "condition") {
    copy.then = (copy.then || []).map(cloneNodeWithNewIds);
    copy.else = (copy.else || []).map(cloneNodeWithNewIds);
  } else if (copy.type === "parallel") {
    copy.branches = (copy.branches || []).map((branch) => ({
      ...branch,
      id: createId("branch"),
      steps: (branch.steps || []).map(cloneNodeWithNewIds),
    }));
  } else if (copy.type === "loop") {
    copy.steps = (copy.steps || []).map(cloneNodeWithNewIds);
  }
  return copy;
}

/** 复制节点：递归重生成内部 ID，只给顶层节点名称加「副本」。 */
export function duplicateFlowNode(node: FlowNode): FlowNode {
  const copy = cloneNodeWithNewIds(node);
  copy.name = `${node.name || "未命名"} 副本`;
  return copy;
}

/** 收集一段节点（含容器分支）里直接调用到的子任务 ID。 */
function directSubflowIds(nodes: FlowNode[]): string[] {
  const ids = new Set<string>();
  const visit = (list: FlowNode[]) => {
    for (const node of list || []) {
      if (!node || typeof node !== "object") continue;
      if (node.type === "subflow" && node.subflow) ids.add(String(node.subflow));
      if (node.type === "condition") { visit(node.then || []); visit(node.else || []); }
      else if (node.type === "parallel") (node.branches || []).forEach((branch) => visit(branch.steps || []));
      else if (node.type === "loop") visit(node.steps || []);
    }
  };
  visit(nodes);
  return [...ids];
}

/** 把整棵节点树里引用的子任务名重映射到新 key（用于跨脚本粘贴子任务冲突改名）。 */
function remapSubflowRefsInNodes(nodes: FlowNode[], idMap: Record<string, string>) {
  for (const node of nodes || []) {
    if (!node || typeof node !== "object") continue;
    if (node.type === "subflow" && node.subflow && idMap[node.subflow]) node.subflow = idMap[node.subflow];
    if (node.type === "condition") { remapSubflowRefsInNodes(node.then || [], idMap); remapSubflowRefsInNodes(node.else || [], idMap); }
    else if (node.type === "parallel") (node.branches || []).forEach((branch) => remapSubflowRefsInNodes(branch.steps || [], idMap));
    else if (node.type === "loop") remapSubflowRefsInNodes(node.steps || [], idMap);
  }
}

/** 跨脚本复制节点时一并带上它（含分支/子任务内部）引用到的全部子任务定义，含多级嵌套。 */
export function collectNodeSubflows(
  node: FlowNode,
  subflows: Record<string, SubflowDefinition> | undefined,
): Record<string, SubflowDefinition> {
  const collected: Record<string, SubflowDefinition> = {};
  const queue = directSubflowIds([node]);
  while (queue.length) {
    const id = queue.shift()!;
    if (id in collected || !subflows || !subflows[id]) continue;
    const sf = clone(subflows[id]);
    collected[id] = sf;
    queue.push(...directSubflowIds(sf.steps || []));
  }
  return collected;
}

/** 跨脚本粘贴整棵节点/步骤：重生成内部节点与分支 ID（保留原名）、v1 遇控制节点升 v2，并合并引用子任务。 */
export function insertNodeCopy(
  definition: FlowDefinition,
  sequencePath: Path,
  index: number,
  sourceNode: FlowNode,
  sourceSubflows: Record<string, SubflowDefinition> = {},
): FlowDefinition {
  let base = definition;
  const sourceType = (sourceNode.type || "test") as NodeType;
  if (sourceType !== "test" && Number(base.schema_version || 1) === 1) {
    base = normalizeDefinition(base);
  }
  const node = cloneNodeWithNewIds(sourceNode);
  if (Number(base.schema_version || 1) !== 1 && !node.type) node.type = "test";

  const targetSubflows = { ...(base.subflows || {}) };
  const mergedSubflows: Record<string, SubflowDefinition> = { ...targetSubflows };
  const idMap: Record<string, string> = {};
  const pendingWrite = new Set<string>();
  const queue = Object.keys(collectNodeSubflows(sourceNode, sourceSubflows));
  const visited = new Set<string>();
  while (queue.length) {
    const oldId = queue.shift()!;
    if (visited.has(oldId)) continue;
    visited.add(oldId);
    const sourceSf = sourceSubflows[oldId];
    if (!sourceSf) continue;
    const existing = targetSubflows[oldId];
    let targetId = oldId;
    if (existing) {
      if (JSON.stringify(existing) === JSON.stringify(sourceSf)) {
        idMap[oldId] = oldId;
        queue.push(...directSubflowIds(sourceSf.steps || []));
        continue;
      }
      let suffix = 1;
      const candidate = () => (suffix === 1 ? `${oldId}_copy` : `${oldId}_copy${suffix}`);
      while (targetSubflows[candidate()] || Object.values(idMap).includes(candidate())) suffix += 1;
      targetId = candidate();
    }
    idMap[oldId] = targetId;
    pendingWrite.add(oldId);
    queue.push(...directSubflowIds(sourceSf.steps || []));
  }

  for (const oldId of pendingWrite) {
    const targetId = idMap[oldId];
    const sourceSf = sourceSubflows[oldId];
    const copiedSf = clone(sourceSf);
    copiedSf.steps = (copiedSf.steps || []).map(cloneNodeWithNewIds);
    remapSubflowRefsInNodes(copiedSf.steps, idMap);
    mergedSubflows[targetId] = copiedSf;
  }
  remapSubflowRefsInNodes([node], idMap);

  const withSubflows = { ...base, subflows: mergedSubflows };
  let sequenceLength = 0;
  try {
    sequenceLength = (getAt<FlowNode[]>(withSubflows, sequencePath) || []).length;
  } catch {
    sequenceLength = 0;
  }
  const targetIndex = Math.min(Math.max(index, 0), sequenceLength);
  return insertNode(withSubflows, sequencePath, targetIndex, node);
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

/** 按节点类型准备插入：v1 流程引入控制节点时自动升级为 v2；首个 subflow 节点补一个示例子任务。 */
export function prepareNodeForInsert(definition: any, type: NodeType): { base: any; node: FlowNode } {
  let base: any = definition || emptyDefinition();
  if (type !== "test" && Number(base.schema_version || 1) === 1) {
    base = normalizeDefinition(base);
  }
  let node = createNode(type);
  if (type === "subflow" && !Object.keys(base.subflows || {}).length) {
    base = { ...base, subflows: { ...(base.subflows || {}), self_check: { name: "产品自检子流程", steps: [createNode("test")] } } };
    node = { ...node, subflow: "self_check" };
  }
  return { base, node };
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

// ---------- v1 步骤列表编辑器的辅助函数（步骤是整个流程最外层的序列） ----------

/** 上移/下移测试项：target 是插入位置（0..length），后移时按插入位置换算。不可变更新，保持 v1。 */
export function moveStep(definition: FlowDefinition, source: number, target: number): FlowDefinition {
  const steps = [...(definition.steps || [])];
  const [step] = steps.splice(source, 1);
  steps.splice(source < target ? target - 1 : target, 0, step);
  return { ...definition, steps } as FlowDefinition;
}

/** 删除测试项。 */
export function removeStep(definition: FlowDefinition, index: number): FlowDefinition {
  const steps = [...(definition.steps || [])];
  steps.splice(index, 1);
  return { ...definition, steps } as FlowDefinition;
}

/** 在任意节点（测试项）的动作序列中插入动作（缺省追加）。 */
export function insertActionAt(definition: FlowDefinition, nodePath: Path, action: Action, actionIndex?: number): FlowDefinition {
  return updateNode(definition, nodePath, (node) => {
    const actions = [...(node.actions || [])];
    actions.splice(actionIndex ?? actions.length, 0, clone(action));
    return { ...node, actions };
  });
}

/** 在顶层步骤的动作序列中插入动作（v1 步骤列表的便捷包装）。 */
export function insertAction(definition: FlowDefinition, stepIndex: number, action: Action, actionIndex?: number): FlowDefinition {
  return insertActionAt(definition, ["steps", stepIndex], action, actionIndex);
}

/** 删除指定测试项中的动作。 */
export function removeAction(definition: FlowDefinition, stepIndex: number, actionIndex: number): FlowDefinition {
  return updateNode(definition, ["steps", stepIndex], (node) => {
    const actions = [...(node.actions || [])];
    actions.splice(actionIndex, 1);
    return { ...node, actions };
  });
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

/** 单步调试断点的候选测试节点：v1 为顶层步骤，v2 递归展开条件/并行/循环与子任务。 */
export interface DebugTestNode {
  id: string;
  name: string;
  /** 所在位置（主流程 / TRUE / 分支名 / 循环体 / 子任务名），用于在断点列表里区分同名测试项 */
  scope: string;
  depth: number;
  /** 测试项的动作列表（断点列表展开后按动作勾选动作断点） */
  actions: Record<string, any>[];
}

/** 动作断点的键：测试节点 ID + # + 动作序号（从 0 起），与后端开始调试接口、执行器同一写法。 */
export function debugActionKey(nodeId: string, index: number): string {
  return `${nodeId}#${index}`;
}

export function collectDebugTestNodes(definition: any): DebugTestNode[] {
  if (!definition) return [];
  const result: DebugTestNode[] = [];
  const actionsOf = (node: any): Record<string, any>[] => (Array.isArray(node?.actions) ? node.actions : []);
  if (Number(definition.schema_version || 1) === 1) {
    (definition.steps || []).forEach((step: any, index: number) => {
      if (!step?.id) return;
      result.push({ id: String(step.id), name: step.name || `第 ${index + 1} 项`, scope: "步骤列表", depth: 0, actions: actionsOf(step) });
    });
    return result;
  }
  function walk(steps: any[], scope: string, depth: number) {
    (steps || []).forEach((node: any) => {
      if (!node) return;
      const type = node.type || "test";
      if (type === "test") {
        if (node.id) result.push({ id: String(node.id), name: node.name || "（未命名）", scope, depth, actions: actionsOf(node) });
        return;
      }
      if (type === "condition") {
        walk(node.then, `${scope} · TRUE`, depth + 1);
        walk(node.else, `${scope} · FALSE`, depth + 1);
      } else if (type === "parallel") {
        (node.branches || []).forEach((branch: any, index: number) => {
          walk(branch?.steps, `${scope} · ${branch?.name || `分支 ${index + 1}`}`, depth + 1);
        });
      } else if (type === "loop") {
        walk(node.steps, `${scope} · 循环体`, depth + 1);
      }
    });
  }
  walk(definition.steps, "主流程", 0);
  Object.entries(definition.subflows || {}).forEach(([id, subflow]: [string, any]) => {
    walk(subflow?.steps, `子任务「${subflow?.name || id}」`, 0);
  });
  return result;
}

/** 大纲搜索用的节点条目：路径 + 节点 + 所在位置（主流程 / TRUE / 分支 / 循环体）。 */
export interface NodeEntry {
  path: Path;
  node: FlowNode;
  scope: string;
}

/** 收集一条序列（主流程或当前子任务）下的全部节点，含容器内部；路径可直接用于选中。 */
export function collectNodeEntries(definition: any, stepsPath: Path, scope = "主流程"): NodeEntry[] {
  const result: NodeEntry[] = [];
  function walk(steps: FlowNode[] | undefined, path: Path, label: string) {
    (steps || []).forEach((node, index) => {
      if (!node) return;
      const nodePath = [...path, index];
      result.push({ path: nodePath, node, scope: label });
      const type = (node.type || "test") as NodeType;
      if (type === "condition") {
        walk(node.then, [...nodePath, "then"], `${label} · TRUE`);
        walk(node.else, [...nodePath, "else"], `${label} · FALSE`);
      } else if (type === "parallel") {
        (node.branches || []).forEach((branch, branchIndex) => {
          walk(branch?.steps, [...nodePath, "branches", branchIndex, "steps"], `${label} · ${branch?.name || `分支 ${branchIndex + 1}`}`);
        });
      } else if (type === "loop") {
        walk(node.steps, [...nodePath, "steps"], `${label} · 循环体`);
      }
    });
  }
  try {
    walk(getAt<FlowNode[]>(definition, stepsPath), stepsPath, scope);
  } catch {
    // 结构异常（JSON 手改坏了）时返回空列表，搜索框不崩
  }
  return result;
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

/** 把 srcPath 处的节点移动到 targetSequencePath 序列的 insertIndex 处（大纲拖拽排序/移入容器用）。
 * 不可变更新，不触碰 schema_version——v1 草稿的排序也保持 v1。 */
export function moveNode(definition: FlowDefinition, srcPath: Path, targetSequencePath: Path, insertIndex: number): FlowDefinition {
  // 两条路径从哪里开始分叉；被移动节点自身的下标
  let fork = 0;
  while (fork < srcPath.length && fork < targetSequencePath.length && srcPath[fork] === targetSequencePath[fork]) fork += 1;
  // 目标序列以被移动节点的路径为前缀：把节点移进它自己的子树，会把树套进自己，直接拒绝
  if (fork === srcPath.length) throw new Error("不能把节点移进它自己的内部");
  const srcIndex = Number(srcPath[srcPath.length - 1]);
  const source = getAt<FlowNode>(definition, srcPath);
  const target = [...targetSequencePath];
  // 先删后插：只有被移动节点所在的序列正好是目标序列的前缀（fork 落在它的父序列上）时，
  // 删除才会让目标路径里同级的那个下标前移一位。源节点藏在别的分支里（fork < 父序列长度）时，
  // 删除它不影响目标路径的任何下标——按这种情况去减，会把节点塞进根本不存在的子序列。
  const sourceSequenceLength = srcPath.length - 1;
  if (fork === sourceSequenceLength && fork < target.length && Number(target[fork]) > srcIndex) {
    target[fork] = Number(target[fork]) - 1;
  }
  // 同一序列内移动：插入点在删除点之后时同样要 -1
  const sameSequence = pathKey(srcPath.slice(0, -1)) === pathKey(targetSequencePath);
  const index = sameSequence && srcIndex < insertIndex ? insertIndex - 1 : insertIndex;
  return insertNode(removeNode(definition, srcPath), target, index, source);
}

/** 遍历流程定义中的全部测试节点（含条件/并行/循环内部与子任务定义里的测试项）。 */
function forEachTestNode(definition: any, visit: (node: any) => void): void {
  const walk = (steps: any[]) => {
    (steps || []).forEach((node: any) => {
      if (!node || typeof node !== "object") return;
      const type = node.type || "test";
      if (type === "test") {
        visit(node);
      } else if (type === "condition") {
        walk(node.then);
        walk(node.else);
      } else if (type === "parallel") {
        (node.branches || []).forEach((branch: any) => walk(branch?.steps));
      } else if (type === "loop") {
        walk(node.steps);
      }
    });
  };
  walk(definition?.steps);
  Object.values(definition?.subflows || {}).forEach((subflow: any) => walk(subflow?.steps));
}

/** 统计流程里测试项总数与勾选「失败后询问是否重测」的数量（全局一键勾选的状态展示用）。 */
export function retryAskStats(definition: any): { total: number; enabled: number } {
  let total = 0;
  let enabled = 0;
  forEachTestNode(definition, (node) => {
    total += 1;
    if (node.retry_ask === true) enabled += 1;
  });
  return { total, enabled };
}

/** 全局设置全部测试项的「失败后询问是否重测」；返回新定义（不可变更新），保持 v1/v2 原格式。 */
export function setAllRetryAsk(definition: any, enabled: boolean): any {
  const next = clone(definition);
  forEachTestNode(next, (node) => {
    if (enabled) node.retry_ask = true;
    else delete node.retry_ask;
  });
  return next;
}

/** 运行收尾动作默认用的通讯项：流程里第一个 Carvera 测试项的通讯项（没写就是内置项 carvera）；没有 Carvera 测试项返回空串。
 *  与后端 compiler._first_carvera_comm 同一口径。 */
export function firstCarveraComm(definition: any): string {
  let comm = "";
  forEachTestNode(definition, (node) => {
    if (!comm && node.protocol === "carvera") comm = String(node.comm || "carvera");
  });
  return comm;
}
