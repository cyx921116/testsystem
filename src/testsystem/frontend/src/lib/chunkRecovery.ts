/**
 * 前端懒加载分包加载失败自动恢复（升级换包后旧标签页自愈）。
 *
 * 场景：服务升级替换了 `_internal/.../static/assets/` 下的 hash 分包，而浏览器里已经打开的旧标签页
 * 内存里仍是旧主包。用户点击尚未加载过的页面时，旧主包去请求已被删除的旧 hash 分包得到 404，
 * Vue Router 动态 import 抛错、Vite 抛出 `vite:preloadError`。此时不重载整页就会一直停在坏状态。
 *
 * 这里对「分包加载失败」统一做一次整页 `location.reload()`（入口 HTML 为 no-cache，刷新必拿到新主包）。
 * 防死循环：sessionStorage 记录最近 60 秒内的自动刷新时间与目标地址——同一目标 60 秒内只自动刷一次，
 * 且全局 60 秒内最多自动刷 2 次；正常导航成功后清空记录。恢复成功用户无感，服务端真缺文件也只停在提示。
 */
import type { Router } from "vue-router";

export const CHUNK_RELOAD_STORAGE_KEY = "pilot_chunk_auto_reload_guard_v1";

const CHUNK_ERROR_RE =
  /Failed to fetch dynamically imported module|Importing a module script failed|error loading dynamically imported module|Unable to preload CSS|Loading chunk [\w-]+ failed|ChunkLoadError/i;

export interface ReloadRecord {
  timestamps: number[];
  target: string;
}

export function isChunkLoadError(error: unknown): boolean {
  let cur: unknown = error;
  for (let depth = 0; depth < 4 && cur; depth++) {
    const msg = typeof cur === "string" ? cur : String((cur as { message?: unknown }).message ?? "");
    if (CHUNK_ERROR_RE.test(msg)) return true;
    cur = (cur as { cause?: unknown }).cause;
  }
  return false;
}

export function parseReloadRecord(raw: string | null): ReloadRecord {
  if (!raw) return { timestamps: [], target: "" };
  try {
    const parsed = JSON.parse(raw) as Partial<ReloadRecord>;
    if (parsed && Array.isArray(parsed.timestamps)) {
      return {
        timestamps: parsed.timestamps.filter((n): n is number => typeof n === "number" && Number.isFinite(n)),
        target: typeof parsed.target === "string" ? parsed.target : "",
      };
    }
  } catch {
    // 非法旧记录按空处理
  }
  return { timestamps: [], target: "" };
}

/** 纯函数判定是否允许本次自动整页刷新，并返回要写入存储的新记录（storage 不可用时可纯内存测试）。 */
export function evaluateChunkReload(
  targetFullPath: string,
  rawRecord: string | null,
  now: number = Date.now(),
  windowMs: number = 60_000,
  maxAttempts: number = 2,
): { allow: boolean; record: string } {
  const prev = parseReloadRecord(rawRecord);
  const recent = prev.timestamps.filter((ts) => now - ts >= 0 && now - ts < windowMs);
  const sameTargetRecently = prev.target === targetFullPath && recent.length > 0 && now - Math.max(...recent) < windowMs;
  if (recent.length >= maxAttempts || (sameTargetRecently && recent.length >= 1)) {
    return { allow: false, record: JSON.stringify({ timestamps: recent, target: prev.target }) };
  }
  const next = { timestamps: [...recent, now], target: targetFullPath };
  return { allow: true, record: JSON.stringify(next) };
}

/** 把自动恢复挂到 Router 与 window 上（幂等：同一 router 实例重复挂载只生效一次）。 */
export function installChunkLoadRecovery(
  router: Router,
  options: { onNotify?: (message: string) => void } = {},
): void {
  const flagKey = "__chunkRecoveryInstalled";
  const r = router as Router & { [flagKey]?: boolean };
  if (r[flagKey]) return;
  r[flagKey] = true;

  const readStorage = (): string | null => {
    try {
      return window.sessionStorage.getItem(CHUNK_RELOAD_STORAGE_KEY);
    } catch {
      return null;
    }
  };
  const writeStorage = (value: string): void => {
    try {
      window.sessionStorage.setItem(CHUNK_RELOAD_STORAGE_KEY, value);
    } catch {
      // 隐私模式禁存储时仍允许单轮尝试（下面用内存标记兜底防本次会话连续重载）
    }
  };
  let memoryRecord: string | null = null;

  const attemptReload = (targetFullPath: string, reason: string): void => {
    const now = Date.now();
    const decision = evaluateChunkReload(targetFullPath, memoryRecord ?? readStorage(), now);
    memoryRecord = decision.record;
    writeStorage(decision.record);
    if (!decision.allow) {
      console.warn("[chunk-recovery] 已自动重载过仍未加载成功，停止自动重载：", targetFullPath, reason);
      options.onNotify?.("页面资源加载失败，可能是升级后缓存残留，请按 Ctrl+F5 强制刷新浏览器后重试。");
      return;
    }
    console.warn("[chunk-recovery] 检测到旧前端分包失效，自动刷新加载新版本：", targetFullPath, reason);
    options.onNotify?.("系统刚完成更新，正在自动刷新加载最新页面资源…");
    // 用 replaceState 把地址指到目标页（不触发 hashchange 避免在刷新前重试坏分包），刷新后直接落在用户想去的页
    try {
      const base = window.location.pathname + window.location.search;
      const normalized = targetFullPath.startsWith("/") ? targetFullPath : `/${targetFullPath}`;
      window.history.replaceState(null, "", `${base}#${normalized}`);
    } catch {
      // history 不可用时直接按当前地址刷新
    }
    // 略延时让提示绘制出来，再整页刷新（首页带 no-cache，必定取到新 hash 主包）
    window.setTimeout(() => {
      try {
        window.location.reload();
      } catch {
        // 非浏览器测试环境兜底
      }
    }, 120);
  };

  // Vite 动态 import 预加载失败事件：payload 为原始错误，preventDefault 阻止 Vite 继续抛出原异常
  window.addEventListener("vite:preloadError", (event: Event) => {
    const err = (event as Event & { payload?: unknown }).payload;
    if (err && !isChunkLoadError(err)) return;
    event.preventDefault();
    const target = router.currentRoute?.value?.fullPath || (typeof window.location.hash === "string" ? window.location.hash.slice(1) : "/") || "/";
    attemptReload(target, "vite:preloadError");
  });

  // 路由级动态 import 兜底（覆盖非 Vite 包装抛错或路由守卫内动态导入失败）
  router.onError((error, to) => {
    if (!isChunkLoadError(error)) return;
    const target = to?.fullPath || router.currentRoute?.value?.fullPath || "/";
    attemptReload(target, (error as Error)?.message || String(error));
  });

  // 正常导航成功后清空防循环计数：下次再遇升级残留仍可自动恢复一次
  router.afterEach(() => {
    memoryRecord = null;
    try {
      window.sessionStorage.removeItem(CHUNK_RELOAD_STORAGE_KEY);
    } catch {
      // 忽略存储异常
    }
  });
}
