/**
 * 全局确认框状态：各页面 `await confirmDialog({...})` 得到用户是否确认，
 * 取代零散的 window.confirm（样式统一、可被自动化、内置浏览器里也不会被拦）。
 */
import { reactive } from "vue";

export interface ConfirmOptions {
  title: string;
  /** 正文（支持换行） */
  message: string;
  /** 确认按钮文字，默认“确定” */
  confirmLabel?: string;
  cancelLabel?: string;
  /** 危险操作：确认按钮变红，且默认焦点落在“取消”上（回车/Esc 不会误触） */
  danger?: boolean;
}

interface ConfirmState {
  open: boolean;
  title: string;
  message: string;
  confirmLabel: string;
  cancelLabel: string;
  danger: boolean;
  settle: ((ok: boolean) => void) | null;
}

export const confirmState = reactive<ConfirmState>({
  open: false,
  title: "",
  message: "",
  confirmLabel: "确定",
  cancelLabel: "取消",
  danger: false,
  settle: null,
});

/** 弹确认框；关闭弹窗、按 Esc、点遮罩都算取消。 */
export function confirmDialog(options: ConfirmOptions): Promise<boolean> {
  confirmState.settle?.(false); // 上一个还开着：先按取消结束它，免得它的 Promise 一直悬着
  return new Promise((resolve) => {
    Object.assign(confirmState, {
      open: true,
      title: options.title,
      message: options.message,
      confirmLabel: options.confirmLabel || "确定",
      cancelLabel: options.cancelLabel || "取消",
      danger: Boolean(options.danger),
      settle: resolve,
    });
  });
}

/** 结束当前确认框（ConfirmDialog 与确认框内部的按钮调用）。 */
export function settleConfirm(ok: boolean) {
  if (!confirmState.open) return;
  confirmState.open = false;
  const settle = confirmState.settle;
  confirmState.settle = null;
  settle?.(ok);
}
