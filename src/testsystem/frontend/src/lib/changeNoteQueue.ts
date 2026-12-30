/** 变更说明对话框的串行队列与请求头编码（纯 TS，不依赖 Vue/DOM，便于复用与测试）。 */

export interface DialogHandle {
  /** 幂等清理：卸载组件并移除挂载节点，清理内部异常不向外抛。 */
  close: () => void;
}

export type OpenDialogFn = (title: string, target: string, onFinish: (note: string | null) => void) => DialogHandle;

interface QueueItem {
  title: string;
  target: string;
  resolve: (note: string) => void;
  reject: (reason: unknown) => void;
}

/**
 * 让 X-Change-Note 始终是后端可 unquote 的 ASCII 百分号编码：
 * - 已编码的 %XX 保持原样，不二次编码；
 * - 非 ASCII / 控制字符整体 encodeURIComponent；
 * - ASCII 串里的裸 % 替换为 %25。
 */
export function normalizeChangeNoteHeader(note: string): string {
  if (!note) return note;
  if (/[^\x20-\x7e]/.test(note)) return encodeURIComponent(note);
  return note.replace(/%(?![0-9a-fA-F]{2})/g, "%25");
}

/** 并发 ask 按 FIFO 逐个弹窗；单个取消/异常只影响自身，并一定释放队列锁。 */
export class ChangeNoteQueue {
  private readonly items: QueueItem[] = [];
  private running = false;
  private readonly openDialog: OpenDialogFn;

  constructor(openDialog: OpenDialogFn) {
    this.openDialog = openDialog;
  }

  ask(title: string, target = ""): Promise<string> {
    return new Promise<string>((resolve, reject) => {
      this.items.push({ title, target, resolve, reject });
      this.pump();
    });
  }

  private pump(): void {
    if (this.running) return;
    const item = this.items.shift();
    if (!item) return;
    this.running = true;
    let handle: DialogHandle | null = null;
    let settled = false;
    const finishOnce = (note: string | null, failure?: unknown, failed = false) => {
      if (settled) return;
      settled = true;
      try { handle?.close(); } catch { /* 清理失败也不能卡住后续队列 */ }
      this.running = false;
      if (failed) item.reject(failure);
      else if (note === null) item.reject(new Error("已取消操作，未提交变更"));
      else item.resolve(encodeURIComponent(note));
      queueMicrotask(() => this.pump());
    };
    try {
      handle = this.openDialog(item.title, item.target, (note) => finishOnce(note));
      // onFinish 在 openDialog 内部同步触发时，handle 还没赋上：拿到 handle 后立刻补一次幂等清理
      if (settled) {
        try { handle?.close(); } catch { /* ignore */ }
      }
    } catch (error) {
      finishOnce(null, error, true);
    }
  }
}
