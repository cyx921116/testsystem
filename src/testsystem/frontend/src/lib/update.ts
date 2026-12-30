/**
 * 在线更新：终端更新页与主服务端控制台共用的一份——接口返回的类型、失败原因的人话说明、
 * 等服务换到新版本的轮询。
 */
import { api } from "./api";

export interface UpdatePackageSummary {
  version: string;
  platform: string;
  size: number;
  sha256: string;
  notes: string;
  published_at: string;
  /** hub = 主服务端分发下来的包；local = 在本机上传的包（没有接入主服务端时用） */
  source: string;
}

/** 已解包就绪的更新：暂存目录在程序目录外面（.update/<版本>/），里面就是发布包的内容 */
export interface UpdateStaged {
  version: string;
  platform: string;
  filename: string;
  archive: string;
  dir: string;
  staged_at: string;
}

/** 最近一次安装的结果；失败时 reason 是原因码，detail 是更新脚本写下的完整说明 */
export interface LastInstall {
  status: "ok" | "failed";
  target: string;
  reason: string;
  at: string;
  /** 安装前留的数据快照（回滚时就是用它还原的） */
  backup?: string;
  /** 老版本写的记录没有这个字段 */
  detail?: string;
}

/** 更新过程留下、等人工确认后再删的目录（都在程序目录旁边） */
export interface UpdateLeftover {
  /** previous = 上一版程序目录（数据已迁出）；kept = 里面还有数据或配置的旧目录；failed = 起不来、已回滚的那一版 */
  kind: string;
  path: string;
  note: string;
}

export const updateFailureReasons: Record<string, string> = {
  "old-process-still-running": "旧服务进程没有按预期退出，未做改动",
  "staging-missing": "暂存的新版本文件不见了，旧版本已重新启动",
  "program-in-use": "同一个程序目录里还有别的进程在运行，未做改动，旧版本已重新启动",
  "previous-dir-in-use": "上一轮留下的旧程序目录删不掉也改不了名，未做改动，旧版本已重新启动",
  "swap-failed": "程序目录改名失败，未做改动，旧版本已重新启动",
  "swap-failed-rolled-back": "新程序目录没能就位，旧版本已恢复并重新启动",
  "data-move-failed-rolled-back": "现网数据没能挪进新程序目录，已整体回滚，旧版本已重新启动",
  "health-check-wrong-version": "新版本起来了，但版本与安装目标不一致，服务仍在运行，需要人工检查",
  "health-check-failed-rolled-back": "新版本没能正常启动，已回滚到旧版本并重新启动",
  "rollback-failed": "回滚没有完成，服务现在没有运行，需要手工处理",
  interrupted: "安装过程被打断（断电/关机？），请重新安装",
  "version-mismatch": "重启后的版本与安装目标不一致，请重新检查更新",
};

export const leftoverKindLabels: Record<string, string> = {
  previous: "上一版程序",
  kept: "含数据的旧目录",
  failed: "启动失败的那一版",
};

/** 失败原因的人话说明：优先用更新脚本写下的完整说明，没有（老版本写的记录）就按原因码给一句 */
export function updateFailureText(record: LastInstall): string {
  return record.detail || updateFailureReasons[record.reason] || record.reason || "原因未知";
}

/** 能在页面上直接删的残留目录：只有不带现网数据的两类；含数据或配置的旧目录要先核对数据再手工删 */
export function leftoverDeletable(item: UpdateLeftover): boolean {
  return item.kind === "previous" || item.kind === "failed";
}

export async function discardUpdateLeftover(item: UpdateLeftover): Promise<{ message: string }> {
  const query = new URLSearchParams({ path: item.path });
  return api<{ message: string }>(`/api/update/leftovers?${query.toString()}`, { method: "DELETE" });
}

/**
 * 等服务换到目标版本：轮询公开的健康检查，版本切过去后带时间戳参数刷新页面（index.html 有强缓存）。
 *
 * 服务起来但报的不是目标版本时去读安装结果：已经记了失败（自动回滚了）就不干等了，把这份记录返回给
 * 页面显示；读不到失败记录就继续等到超时。刚触发安装时旧服务还在，这时读到的可能是上一次安装留下的
 * 旧记录，所以要等服务真正断开过（或者触发 15 秒之后）才认。
 */
export async function waitForUpdatedService(options: {
  target: string;
  note: (text: string) => void;
  /** 读一次最近的安装结果（读不到返回 null） */
  lastInstall: () => Promise<LastInstall | null>;
  /** 刷新后回到的地址（不含版本参数） */
  reloadTo?: string;
  timeoutMs?: number;
  signal?: AbortSignal;
  canReload?: () => boolean;
}): Promise<LastInstall | null> {
  const target = options.target;
  const note = options.note;
  const deadline = Date.now() + (options.timeoutMs ?? 4 * 60 * 1000);
  // 旧服务在响应发出 1 秒后才开始停；过了这个时间还活着且不是目标版本，就是回滚后重新起来的旧版本
  const trustResultAfter = Date.now() + 15000;
  const reloadTo = options.reloadTo || "/#/update";
  const signal = options.signal;
  const aborted = () => Boolean(signal?.aborted);
  const sleep = (ms: number) => new Promise<void>((resolve) => {
    const timer = window.setTimeout(done, ms);
    function done() {
      window.clearTimeout(timer);
      signal?.removeEventListener("abort", done);
      resolve();
    }
    signal?.addEventListener("abort", done, { once: true });
    if (aborted()) done();
  });
  note("服务正在重启，页面马上会自动恢复…");
  let wentDown = false;
  while (Date.now() < deadline && !aborted()) {
    await sleep(2000);
    if (aborted()) break;
    let version = "";
    try {
      const response = await fetch(`/api/health?t=${Date.now()}`, { cache: "no-store", signal });
      if (aborted()) break;
      if (!response.ok) continue;
      version = String(((await response.json()) as { version?: string }).version || "");
    } catch {
      if (aborted()) break;
      wentDown = true;
      continue; // 服务还没起来
    }
    if (aborted()) break;
    if (version === target) {
      note(`已更新到 v${target}，正在刷新页面…`);
      await sleep(1200);
      if (aborted() || (options.canReload && !options.canReload())) {
        note(`已更新到 v${target}，可手动刷新页面加载新版本`);
        return null;
      }
      window.location.href = `${reloadTo}${reloadTo.includes("?") ? "&" : "?"}v=${Date.now()}`;
      return null;
    }
    if (!wentDown && Date.now() < trustResultAfter) continue; // 旧服务还没停：这时读到的安装结果不可信
    note(`服务已恢复（v${version}），但还不是目标版本 ${target}：正在确认安装结果…`);
    const record = await options.lastInstall();
    if (aborted()) break;
    if (record && record.status === "failed" && record.target === target) return record;
    note(`服务已恢复（v${version}），但还不是目标版本 ${target}：可能已自动回滚，稍后刷新本页查看安装结果`);
  }
  if (aborted()) return null;
  note("等了 4 分钟还没看到新版本：服务可能在自动回滚，请刷新本页查看安装结果");
  return null;
}
