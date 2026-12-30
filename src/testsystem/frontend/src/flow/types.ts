/**
 * 图形流程编辑器的类型定义：与后端 v2 控制流流程 JSON（control_compiler.py）一一对应。
 * 流程定义最终会编译为同一份 JSON 提交后端，字段名保持 snake_case 与后端一致。
 */

/** 控制流节点类型：测试项 / 条件 / 并行 / 循环 / 子流程调用。 */
import type { ItemChartSpec } from "../lib/itemCharts";

export type NodeType = "test" | "condition" | "parallel" | "loop" | "subflow";
/** 路径：从流程定义根到目标值的键/下标序列（不可变更新用）。 */
export type Path = Array<string | number>;

/** 动作（request/send/receive/execute/set/extract/assert/sleep/flash/print），字段随类型而异。 */
export interface Action {
  type: string;
  /** 屏蔽：执行时跳过这个动作（不执行、不占通讯与超时预算），编辑器里淡化加“已屏蔽”胶囊 */
  disabled?: boolean;
  [key: string]: unknown;
}

/** 断言/条件表达式：实际值 + 操作符 + 期望值（truthy/exists 无期望值）。 */
export interface Assertion {
  actual: unknown;
  operator: string;
  expected?: unknown;
  /** 断言检查项短名称（可选）：报告断言明细优先按它展示和分组 */
  label?: string;
}

/** 控制流节点：公共字段 + 各类型专属字段（按 type 取用）。 */
export interface FlowNode {
  id: string;
  name: string;
  type: NodeType;
  on_fail: "stop" | "continue";
  // test 节点
  /** 通讯协议类型（serial、can…）。 */
  protocol?: string;
  /** 选用的通讯项名字（通讯配置页里同一类型可建多个，如 serial_2）；不填 = 用该协议的内置项。 */
  comm?: string;
  timeout_ms?: number;
  retries?: number;
  /** 屏蔽：执行时跳过这个测试项（不跑动作、不计入判定），报告里显示 SKIP。 */
  disabled?: boolean;
  /** 失败后询问是否重测：断言/执行失败时弹窗让操作员决定重测与否（重测从本项第一个动作重跑） */
  retry_ask?: boolean;
  /** 人工弹窗显示的设备诊断参数 key（control:xxx / monitor:xxx / info:xxx）；不填 = 弹窗不显示设备诊断 */
  diagnostic_params?: string[];
  /** 通用曲线图表配置：选变量/数组生成折线图，测试项旁显示通用曲线图标并弹窗（可设 auto_open 自动弹出） */
  charts?: ItemChartSpec[];
  actions?: Action[];
  /** 测试项收尾清理动作：每次尝试通过/失败/重测/终止/调试中止/超时退出前都执行（禁交互弹窗，逐条限时且异常隔离）。 */
  cleanup_actions?: Action[];
  // condition 节点
  condition?: Assertion;
  then?: FlowNode[];
  else?: FlowNode[];
  // parallel 节点
  branches?: Branch[];
  max_workers?: number;
  // loop 节点
  mode?: "count" | "while";
  count?: number;
  max_iterations?: number;
  break_on_fail?: boolean;
  steps?: FlowNode[];
  // subflow 节点
  subflow?: string;
  inputs?: Record<string, unknown>;
}

/** 并行分支：独立 ID 与节点序列。 */
export interface Branch {
  id: string;
  name: string;
  on_fail?: "stop" | "continue";
  steps: FlowNode[];
}

/** 子流程定义（脚本级 subflows 字典的值）。 */
export interface SubflowDefinition {
  name: string;
  steps: FlowNode[];
}

/** 流程定义根（v2 控制流）：与后端编译器输出结构一致。 */
export interface FlowDefinition {
  schema_version: number;
  name: string;
  product_model: string;
  station_code?: string;
  variables: Record<string, unknown>;
  steps: FlowNode[];
  subflows: Record<string, SubflowDefinition>;
  /** 流程级运行收尾动作：整场运行结束（通过/失败/终止）后执行（禁交互弹窗，逐条限时且异常隔离）。
   *  不写 = 含 Carvera 测试项时默认关主轴 / 退出激光模式 / 关外部输出；空数组 = 运行结束什么都不做。 */
  finish_actions?: Action[];
}

/** 固件仓条目（flash 动作选择固件时的候选信息）。 */
export interface FirmwareInfo {
  name: string;
  version?: string;
  product_model?: string;
  description?: string;
}

/** 节点类型 → 中文名（节点库与画布标题）。 */
export const nodeLabels: Record<NodeType, string> = {
  test: "测试项",
  condition: "条件判断",
  parallel: "并行执行",
  loop: "循环",
  subflow: "调用子任务",
};

/** 动作类型 → 中文名。 */
export const actionLabels: Record<string, string> = {
  request: "发送并等待响应",
  send: "仅发送",
  receive: "等待接收",
  execute: "设备操作",
  read_signals: "读取设备信号",
  set: "设置变量",
  calc: "计算表达式",
  extract: "文本提数",
  probe_alloc: "探针地址分配（批次+序列去零不重复）",
  assert: "结果断言",
  sleep: "延时等待",
  flash: "固件烧录",
  print: "打印变量",
  confirm: "人工确认（弹窗）",
  input: "人工输入数值（弹窗）",
  camera_view: "摄像头实时画面（弹窗）",
  ble_provision: "蓝牙配网",
  foreach: "循环遍历",
  manual_jog: "手动点动调节（弹窗）",
};

/** 断言操作符 → 中文名。 */
export const operatorLabels: Record<string, string> = {
  equals: "等于",
  not_equals: "不等于",
  contains: "包含",
  not_contains: "不包含",
  regex: "正则匹配",
  gt: "大于",
  gte: "大于等于",
  lt: "小于",
  lte: "小于等于",
  between: "数值区间",
  truthy: "为真",
  exists: "存在且非空",
};
