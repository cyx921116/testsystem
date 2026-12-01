/**
 * 后端请求封装：自动 JSON 序列化请求体、解析响应；
 * 非 2xx 时提取 FastAPI detail/编译错误并抛出带可读消息的 Error（error.status 附状态码）；
 * 401 时调用全局未授权处理（跳转登录页，登录/会话探测接口除外）。
 */

export class ApiError extends Error {
  status?: number;
}

type UnauthorizedHandler = () => void;
let onUnauthorized: UnauthorizedHandler | null = null;

export function setUnauthorizedHandler(handler: UnauthorizedHandler) {
  onUnauthorized = handler;
}

type ConnectivityHandler = (online: boolean) => void;
let onConnectivity: ConnectivityHandler | null = null;

/** 注册后端连通性回调：任何请求成功视为在线，网络层失败（fetch 抛 TypeError）视为离线。 */
export function setConnectivityHandler(handler: ConnectivityHandler) {
  onConnectivity = handler;
}

interface ApiOptions {
  method?: string;
  body?: unknown;
}

export async function api<T = unknown>(url: string, options: ApiOptions = {}): Promise<T> {
  const init: RequestInit = { method: options.method || "GET", headers: {} };
  if (options.body !== undefined) {
    if (options.body instanceof Blob) {
      init.body = options.body;
    } else {
      (init.headers as Record<string, string>)["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
  }
  let response: Response;
  try {
    response = await fetch(url, init);
  } catch {
    // 网络层失败（服务重启/停止、连接被重置）：浏览器原文是 "Failed to fetch"，换成可读提示
    onConnectivity?.(false);
    throw new ApiError("无法连接后端服务：服务可能已重启或停止，请刷新页面重试");
  }
  onConnectivity?.(true);
  const text = await response.text();
  let payload: any = null;
  if (text) {
    try { payload = JSON.parse(text); } catch { payload = text; }
  }
  if (!response.ok) {
    let message = payload?.detail || payload?.message || `请求失败（HTTP ${response.status}）`;
    if (typeof message === "object") {
      message = message.message || (Array.isArray(message) ? message.map((item: any) => item.msg).join("；") : JSON.stringify(message));
      if (payload?.detail?.errors) message += `：${payload.detail.errors.join("；")}`;
    }
    const error = new ApiError(message);
    error.status = response.status;
    if (response.status === 401 && !["/api/auth/login", "/api/auth/me"].includes(url)) onUnauthorized?.();
    throw error;
  }
  return payload as T;
}
