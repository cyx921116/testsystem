/**
 * 后端请求封装：自动 JSON 序列化请求体、解析响应；
 * 非 2xx 时提取 FastAPI detail/编译错误并抛出带可读消息的 Error（error.status 附状态码）；
 * 401 时调用全局未授权处理（跳转登录页，登录/会话探测接口除外）。
 */

export class ApiError extends Error {
  status?: number;
  /** 服务端给出的结构化 detail（原文）：message 只是其中可读的那一句，页面要更多字段时从这里取 */
  detail?: unknown;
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

const scopedQueries: { prefix: string; query: string }[] = [];

/**
 * 给某个路径前缀下的请求自动附加一段查询参数。
 * 主服务端控制台在云端角色下要带上 ?site=：复用的页面（流程编排等）自己拼的地址不用逐处改。
 * 地址里已经带了同名参数时不再重复附加。
 */
export function setScopedQuery(prefix: string, query: string) {
  const existing = scopedQueries.find((item) => item.prefix === prefix);
  if (existing) existing.query = query;
  else scopedQueries.push({ prefix, query });
}

function scoped(url: string): string {
  let result = url;
  for (const { prefix, query } of scopedQueries) {
    if (!query || (url !== prefix && !url.startsWith(prefix))) continue;
    const key = `${query.split("=")[0]}=`;
    if (result.includes(key)) continue;
    result += `${result.includes("?") ? "&" : "?"}${query}`;
  }
  return result;
}

interface ApiOptions {
  method?: string;
  body?: unknown;
}

/** 把失败响应的文本解析成可读的 ApiError（JSON / 编译错误列表 / 纯文本兜底）。 */
function buildApiError(status: number, text: string, url: string): ApiError {
  let payload: any = null;
  if (text) {
    try { payload = JSON.parse(text); } catch { payload = text; }
  }
  let message = payload?.detail || payload?.message || `请求失败（HTTP ${status}）`;
  if (typeof message === "object") {
    message = message.message || (Array.isArray(message) ? message.map((item: any) => item.msg).join("；") : JSON.stringify(message));
    if (payload?.detail?.errors) message += `：${payload.detail.errors.join("；")}`;
  }
  const error = new ApiError(message);
  error.status = status;
  if (payload?.detail && typeof payload.detail === "object") error.detail = payload.detail;
  if (status === 401 && !["/api/auth/login", "/api/auth/me"].includes(url)) onUnauthorized?.();
  return error;
}

function requestInit(options: ApiOptions): RequestInit {
  const init: RequestInit = { method: options.method || "GET", headers: {} };
  if (options.body !== undefined) {
    if (options.body instanceof Blob) {
      init.body = options.body;
    } else {
      (init.headers as Record<string, string>)["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
  }
  return init;
}

async function fetchOrThrow(url: string, init: RequestInit): Promise<Response> {
  try {
    const response = await fetch(scoped(url), init);
    onConnectivity?.(true);
    return response;
  } catch {
    // 网络层失败（服务重启/停止、连接被重置）：浏览器原文是 "Failed to fetch"，换成可读提示
    onConnectivity?.(false);
    throw new ApiError("无法连接后端服务：服务可能已重启或停止，请刷新页面重试");
  }
}

export async function api<T = unknown>(url: string, options: ApiOptions = {}): Promise<T> {
  const response = await fetchOrThrow(url, requestInit(options));
  const text = await response.text();
  if (!response.ok) throw buildApiError(response.status, text, url);
  let payload: any = null;
  if (text) {
    try { payload = JSON.parse(text); } catch { payload = text; }
  }
  return payload as T;
}

/** 下载二进制响应（Excel 导出等）：错误处理与 api() 一致，成功返回 Blob。 */
export async function apiBlob(url: string, options: ApiOptions = {}): Promise<Blob> {
  const response = await fetchOrThrow(url, requestInit(options));
  if (!response.ok) throw buildApiError(response.status, await response.text(), url);
  return response.blob();
}
