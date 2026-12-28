/**
 * 流程“一句话摘要”：把测试项/控制节点翻译成产线人员看得懂的中文句子，
 * 卡片收起时也能一眼看懂这项在测什么、怎么判、失败怎么办。
 * 只用于展示（编辑时实时更新），不参与编译与执行。
 */
import { resolveInputMode } from "../lib/inputMode";
import { operatorLabels } from "./types";

function text(value: unknown, max = 48): string {
  if (value === undefined || value === null) return "";
  const raw = Array.isArray(value) ? value.join("~") : String(value);
  return raw.length > max ? `${raw.slice(0, max)}…` : raw;
}

/** 断言/条件 → “实际值 判断方式 期望值”。 */
export function assertionSentence(condition: Record<string, any> | undefined): string {
  if (!condition) return "（未配置条件）";
  const actual = text(condition.actual, 32) || "（实际值）";
  const operator = operatorLabels[condition.operator] || String(condition.operator || "");
  const expected = condition.expected === undefined || condition.expected === null ? "" : text(condition.expected, 32);
  return `${actual} ${operator}${expected ? ` ${expected}` : ""}`.trim();
}

/** 一个动作的自然语言描述。 */
export function actionSentence(action: Record<string, any>): string {
  switch (action.type) {
    case "request":
      return `发送「${text(action.data ?? action.command, 32) || "指令"}」${action.save_as ? `并保存为 ${action.save_as}` : ""}`;
    case "send":
      return `下发「${text(action.data ?? action.command, 32) || "指令"}」`;
    case "receive":
      return `等待设备响应${action.save_as ? `并保存为 ${action.save_as}` : ""}`;
    case "execute":
      return `执行设备操作 ${text(action.operation, 28) || "（未选操作）"}${action.save_as ? ` 并保存为 ${action.save_as}` : ""}`;
    case "read_signals": {
      const keys = Array.isArray(action.signals) ? action.signals : [];
      return keys.length ? `读取设备信号 ${text(keys.join("、"), 36)}` : "读取设备信号（尚未选择信号）";
    }
    case "set":
      return action.append === true
        ? `向数组 ${text(action.variable, 20)} 追加 ${text(action.value, 28)}`
        : `设置 ${text(action.variable, 20)} = ${text(action.value, 28)}`;
    case "foreach":
      return `循环遍历 ${text(Array.isArray(action.items) ? action.items.join(",") : action.items, 32)}（变量 ${text(action.variable || "item", 12)}，${Array.isArray(action.actions) ? action.actions.length : 0} 个动作）`;
    case "calc":
      return `计算 ${text(action.variable, 20)} = ${text(action.expression, 36)}`;
    case "extract":
      return `从 ${text(action.source, 20)} 提取数值到 ${text(action.variable, 20)}`;
    case "probe_alloc":
      return `按 ${text(action.source, 20)} 的 R 后 7 位（批次非零位+序列去一零）分配探针地址到 ${text(action.variable, 18)}（台账不重复）`;
    case "assert":
      return `判断 ${assertionSentence(action)}`;
    case "sleep":
      return `等待 ${text(action.duration_ms ?? action.ms ?? 0, 12)} ms`;
    case "flash":
      return `烧录固件${action.firmware ? ` ${text(action.firmware, 28)}` : "（尚未选择固件）"}`;
    case "print":
      return `打印 ${action.label ? `${text(action.label, 16)}=` : ""}${text(action.value, 32)}`;
    case "confirm":
      return `弹窗确认：${text(action.message, 40) || "请确认后继续"}`;
    case "manual_jog":
      return `弹窗手动点动调节（可点动、回零、解锁、恢复），员工完成后继续：${text(action.message, 28)}`;
    case "input":
      // 是非题（弹窗是「是 / 否」按钮）说成“选择”，要填数的测量值说成“输入”
      return resolveInputMode(action) === "yes_no"
        ? `弹窗选择是 / 否 ${text(action.variable, 18) || "结果"}：${text(action.message, 32)}`
        : `弹窗输入 ${text(action.variable, 18) || "数值"}：${text(action.message, 32)}`;
    case "camera_view":
      return `查看摄像头画面：${text(action.message, 36) || "请确认画面"}`;
    case "ble_provision":
      return `蓝牙配网${action.ssid ? `到 ${text(action.ssid, 24)}` : ""}`;
    default:
      return text(action.data ?? action.value ?? action.message, 36) || String(action.type || "动作");
  }
}

/** 测试项的“一句话”：动作按顺序串起来，控制节点也能用。 */
export function nodeSentence(node: Record<string, any>): string {
  const type = node?.type || "test";
  if (type === "condition") {
    return `如果 ${assertionSentence(node.condition)}，走 TRUE 分支（${(node.then || []).length} 项），否则走 FALSE 分支（${(node.else || []).length} 项）`;
  }
  if (type === "loop") {
    const condition = node.mode === "while"
      ? `当 ${assertionSentence(node.condition)} 时重复`
      : `重复 ${node.count ?? 1} 次`;
    return `${condition}（最多 ${node.max_iterations ?? 20} 轮，循环体 ${(node.steps || []).length} 项）`;
  }
  if (type === "parallel") {
    const branches = (node.branches || []).map((branch: any, index: number) => branch?.name || `分支 ${index + 1}`);
    return `并行 ${branches.length} 路：${branches.join("、") || "暂无分支"}`;
  }
  if (type === "subflow") {
    return `调用子任务「${node.subflow || "未选择"}」`;
  }
  const actions = node?.actions || [];
  // 已屏蔽的动作照常列出来但标明“（已屏蔽）”：卡片收起时也能看出这一项实际会执行哪些动作
  const body = actions.length
    ? actions
        .map((action: Record<string, any>) => `${actionSentence(action)}${action.disabled === true ? "（已屏蔽）" : ""}`)
        .join("，然后")
    : "还没有配置动作";
  const fail = node.on_fail === "continue" ? "（失败后继续）" : "";
  return `${body}${fail}`;
}
