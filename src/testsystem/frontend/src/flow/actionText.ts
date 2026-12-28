/**
 * 动作的一行摘要（步骤列表 / 大纲动作明细共用）：类型中文名 + 关键参数。
 * 只做展示，不做编辑；编辑表单（ActionFields）按需渲染，避免长流程展开时一次创建上千个输入框。
 */
import { resolveInputMode } from "../lib/inputMode";
import { carveraOperations } from "../lib/constants";
import { actionLabels, operatorLabels } from "./types";

export function actionTitle(action: Record<string, any>): string {
  return actionLabels[action.type] || String(action.type || "");
}

export function actionSummary(action: Record<string, any>): string {
  const text = (value: unknown, max = 56) => (value === undefined || value === null ? "" : String(value).slice(0, max));
  switch (action.type) {
    case "request":
    case "send":
    case "receive":
      return [text(action.comm), text(action.data ?? action.command)].filter(Boolean).join(" · ");
    case "execute":
      return text(carveraOperations[action.operation] || action.operation);
    case "read_signals": {
      const keys = Array.isArray(action.signals) ? action.signals : [];
      return keys.length ? `读取 ${keys.length} 个信号` : "未选择信号";
    }
    case "set":
      if (action.append === true) return `${text(action.variable)} 追加 ${text(action.value)}`;
      return [text(action.variable), "=", text(action.value)].filter(Boolean).join(" ");
    case "foreach": {
      const cnt = Array.isArray(action.actions) ? action.actions.length : 0;
      const items = Array.isArray(action.items) ? `[${action.items.join(", ")}]` : String(action.items ?? "");
      return `遍历 ${text(items, 40)}（循环变量 ${text(action.variable || "item", 12)}，${cnt} 个动作）`;
    }
    case "calc":
      return [text(action.variable), "=", text(action.expression)].filter(Boolean).join(" ");
    case "extract":
      return `${text(action.source)} → ${text(action.variable)}`;
    case "probe_alloc":
      // 探针地址分配：SN 来源 → 地址变量（详情看 save_as 的 summary）
      return `${text(action.source)} → ${text(action.variable)}（批次+序列去零防重复）`;
    case "assert":
      return `${text(action.actual)} ${operatorLabels[action.operator] || action.operator || ""} ${text(action.expected)}`.trim();
    case "sleep":
      return `${text(action.duration_ms ?? action.ms ?? action.timeout_ms)} ms`;
    case "flash":
      return text(action.firmware);
    case "ble_provision":
      // 蓝牙配网：SSID + 设备定位方式（填了 MAC/名称显示之，留空显示自动扫描）
      return [text(action.ssid), text(action.device_address || action.device_name) || "自动扫描设备"]
        .filter(Boolean)
        .join(" · ");
    case "print":
      return text(action.value);
    case "confirm":
    case "camera_view":
      return text(action.message);
    case "manual_jog":
      return `手动点动（轴 ${Array.isArray(action.axes) ? action.axes.join("/") : "X/Y/Z"}）· ${text(action.message, 36)}`;
    case "input": {
      // 是非题（弹窗是「是 / 否」按钮）在摘要里标出来：列表上一眼能看出哪些输入项不用填数
      const form = resolveInputMode(action);
      return [text(action.message), form === "yes_no" ? "是 / 否" : ""].filter(Boolean).join(" · ");
    }
    default:
      return text(action.data ?? action.value ?? action.message);
  }
}
