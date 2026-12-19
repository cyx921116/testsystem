/**
 * 测试项模板：给“小白”用户用的常见测试场景起步内容。
 * 选一个模板就生成带默认动作的测试项，用户只需在卡片里改写指令、变量和期望值；
 * 所有模板都复用现有动作结构，不引入新的流程语法。
 */
import { clone, createAction, createId, createNode } from "./model";
import type { FlowNode } from "./types";

export interface StepTemplate {
  id: string;
  name: string;
  description: string;
  /** 生成的测试项名称 */
  nodeName: string;
}

export const STEP_TEMPLATES: StepTemplate[] = [
  {
    id: "blank",
    name: "空白测试项",
    description: "发送一条指令并判断应答（最基础的测试项）",
    nodeName: "新测试项",
  },
  {
    id: "request_assert",
    name: "发送指令并判断应答",
    description: "发送指令 → 保存应答 → 判断是否等于期望值",
    nodeName: "发送指令并判断应答",
  },
  {
    id: "voltage_range",
    name: "发送指令并判断数值范围",
    description: "发送指令 → 保存数值 → 判断是否在上下限之间",
    nodeName: "发送指令并判断数值范围",
  },
  {
    id: "extract_range",
    name: "从应答提取数值并判断",
    description: "发送指令 → 用正则提取数字 → 判断是否在范围内",
    nodeName: "从应答提取数值并判断",
  },
  {
    id: "read_signals",
    name: "读取设备信号",
    description: "读取通讯项里配置的设备信号，结果保存到 ${signals.信号名}",
    nodeName: "读取设备信号",
  },
  {
    id: "delay",
    name: "延时等待",
    description: "等待一段时间再继续后面的测试项",
    nodeName: "延时等待",
  },
  {
    id: "confirm",
    name: "人工确认",
    description: "弹窗提示操作员目视/听取确认后继续",
    nodeName: "人工确认",
  },
  {
    id: "input",
    name: "人工输入数值",
    description: "弹窗让操作员填写外部仪表读数并保存为变量",
    nodeName: "人工输入数值",
  },
  {
    id: "flash",
    name: "固件烧录",
    description: "烧录固件并保存结果（可在固件仓选择固件）",
    nodeName: "固件烧录",
  },
  {
    id: "execute",
    name: "设备操作",
    description: "执行设备操作（如 Modbus 读寄存器、Carvera status 等）",
    nodeName: "设备操作",
  },
];

/** 取模板元信息；未知模板退回空白测试项。 */
export function templateOf(id: string): StepTemplate {
  return STEP_TEMPLATES.find((template) => template.id === id) || STEP_TEMPLATES[0];
}

/**
 * 按模板创建测试项节点。
 * protocol / comm 由调用方按上一项自动继承；未指定时用内置仿真器。
 */
export function createTestFromTemplate(id: string, protocol?: string, comm?: string): FlowNode {
  const template = templateOf(id);
  const base = createNode("test");
  const proto = protocol || "simulator";
  const node: FlowNode = {
    ...base,
    id: createId("test"),
    name: template.nodeName,
    protocol: proto,
    timeout_ms: 5000,
    retries: 0,
    on_fail: "stop",
  };
  if (comm) node.comm = comm;

  if (id === "flash") {
    // 烧录可能持续数分钟（LPC 应用固件实测 6~8 分钟）：测试项自身时限给足，烧录超时仍由后端/动作决定
    node.timeout_ms = 1_800_000;
    node.actions = clone([createAction("flash", proto)]);
  } else if (id === "blank") {
    node.actions = [createAction("request", proto), createAction("assert", proto)];
  } else if (id === "request_assert") {
    node.actions = [
      { ...createAction("request", proto), data: "AT+TEST?", save_as: "response" },
      { ...createAction("assert", proto), actual: "${response}", operator: "equals", expected: "PASS" },
    ];
  } else if (id === "voltage_range") {
    node.actions = [
      { ...createAction("request", proto), data: "AT+VOLTAGE?", save_as: "voltage" },
      { ...createAction("assert", proto), actual: "${voltage}", operator: "between", expected: [11.5, 12.5] },
    ];
  } else if (id === "extract_range") {
    node.actions = [
      { ...createAction("request", proto), data: "AT+VOLTAGE?", save_as: "response" },
      {
        type: "extract", source: "${response}", pattern: "([\\d.]+)", variable: "voltage",
      },
      { type: "assert", actual: "${voltage}", operator: "between", expected: [11.5, 12.5] },
    ];
  } else if (id === "read_signals") {
    node.actions = [{ ...createAction("read_signals", proto), signals: [] }];
  } else if (id === "delay") {
    node.actions = [{ type: "sleep", duration_ms: 1000 }];
  } else if (id === "confirm") {
    node.actions = [{ ...createAction("confirm", proto), message: "请确认后继续" }];
  } else if (id === "input") {
    node.actions = [{ ...createAction("input", proto), message: "请输入读数", variable: "manual_value" }];
  } else if (id === "execute") {
    node.actions = clone([createAction("execute", proto)]);
  } else {
    node.actions = [createAction("request", proto), createAction("assert", proto)];
  }
  return node;
}
