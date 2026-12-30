import { createApp } from "vue";
import ChangeNoteDialog from "../components/ChangeNoteDialog.vue";

let active = false;

/** 只允许一次提交占用对话框，说明不跨操作保留。返回可直接放进请求头的 UTF-8 编码。 */
export function askChangeNote(title: string, target = ""): Promise<string> {
  if (active) return Promise.reject(new Error("请先完成当前变更登记"));
  active = true;
  return new Promise((resolve, reject) => {
    const root = document.createElement("div");
    document.body.appendChild(root);
    const app = createApp(ChangeNoteDialog, {
      title, target,
      onFinish(note: string | null) {
        app.unmount();
        root.remove();
        active = false;
        if (note === null) reject(new Error("已取消操作，未提交变更"));
        else resolve(encodeURIComponent(note));
      },
    });
    app.mount(root);
  });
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
