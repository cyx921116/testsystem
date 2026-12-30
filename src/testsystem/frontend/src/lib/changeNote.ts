import { createApp, type App } from "vue";
import ChangeNoteDialog from "../components/ChangeNoteDialog.vue";
import { ChangeNoteQueue } from "./changeNoteQueue";

const queue = new ChangeNoteQueue((title, target, onFinish) => {
  const root = document.createElement("div");
  let app: App<Element> | null = null;
  let appended = false;
  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    try { app?.unmount(); } catch { /* 卸载异常也继续移除 DOM */ }
    try { if (appended || root.parentNode) root.remove(); } catch { /* ignore */ }
  };
  try {
    document.body.appendChild(root);
    appended = true;
    app = createApp(ChangeNoteDialog, { title, target, onFinish });
    app.mount(root);
  } catch (error) {
    close();
    throw error;
  }
  return { close };
});

/** 变更说明按 FIFO 排队弹窗，不会与并发写入互相拒绝。返回可直接放进请求头的 UTF-8 百分号编码。 */
export function askChangeNote(title: string, target = ""): Promise<string> {
  return queue.ask(title, target);
}

export function changeAction(method: string, url: string) {
  const path = url.split("?")[0];
  if (method === "PUT" && /^\/api\/scripts\/\d+$/.test(path)) return "保存流程";
  if (method !== "POST") return "";
  if (path === "/api/scripts") return "新建流程";
  if (/^\/api\/scripts\/\d+\/publish$/.test(path)) return "发布流程";
  if (/^\/api\/scripts\/\d+\/move$/.test(path)) return "移动流程";
  if (path === "/api/firmware") return "登记固件";
  if (path === "/api/firmware/upload") return "上传固件";
  if (/^\/api\/firmware\/[^/]+\/activate$/.test(path)) return "激活固件";
  return "";
}
