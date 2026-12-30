import { askChangeNote, changeAction } from "./changeNote";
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
  changeNote?: string;
  changeTarget?: string;
}

/** 常见参数校验错误按类型转成中文（后端 422 只保证 loc/msg/type/ctx，msg 本身是英文）。 */
const VALIDATION_LABELS: Record<string, string> = {
  string_too_long: "长度不能超过 {max} 个字符",
  string_too_short: "长度至少需要 {min} 个字符",
  missing: "缺少该字段",
  string_type: "内容类型不对",
  enum: "不在允许的选项里",
  greater_than_equal: "不能小于 {ge}",
  less_than_equal: "不能大于 {le}",
};

/** 一条校验错误转成「字段名：原因」；字段名取 loc 最后一段（body 里的顶层字段不留前缀）。 */
function describeValidationError(item: any): string {
  const loc = Array.isArray(item.loc) ? item.loc.map(String) : [];
  const field = loc.length && loc[loc.length - 1] !== "body" ? loc[loc.length - 1] : "";
  const template = VALIDATION_LABELS[String(item.type || "")];
  const text = template
    ? template
        .replace("{max}", item.ctx?.max_length)
        .replace("{min}", item.ctx?.min_length)
        .replace("{ge}", item.ctx?.ge)
        .replace("{le}", item.ctx?.le)
    : String(item.msg || "参数不合法");
  return field ? `${field}：${text}` : text;
}

/** 把失败响应的文本解析成可读的 ApiError（JSON / 编译错误列表 / 纯文本兜底）。 */
function buildApiError(status: number, text: string, url: string): ApiError {
  let payload: any = null;
  if (text) {
    try { payload = JSON.parse(text); } catch { payload = text; }
  }
  let message = payload?.detail || payload?.message || `请求失败（HTTP ${status}）`;
  if (typeof message === "object") {
    message = message.message || (Array.isArray(message) ? message.map(describeValidationError).join("；") : JSON.stringify(message));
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
  const init = requestInit(options);
  const action = changeAction(init.method || "GET", url);
  if (action) {
    const body = options.body as { definition?: { name?: string }; source?: string } | undefined;
    const target = options.changeTarget || body?.definition?.name || body?.source || url.split("?")[0];
    const note = options.changeNote || await askChangeNote(action, target);
    (init.headers as Record<string, string>)["X-Change-Note"] = note;
  }
  const response = await fetchOrThrow(url, init);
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

/**
 * 带上传进度的大文件直传（请求体是文件原始字节）：fetch 拿不到「发出去了多少」，这里用 XMLHttpRequest。
 * 错误处理与 api() 一致；onProgress 收到的是「浏览器 → 后端」已发送的百分比（0~100）。
 * 注意它发完（100%）只表示后端已收齐，后端再往设备写的那一段要靠各自的进度接口轮询。
 */
export function apiUpload<T = unknown>(url: string, file: Blob, onProgress?: (percent: number) => void): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", scoped(url));
    if (onProgress && request.upload) {
      request.upload.onprogress = (event: ProgressEvent) => {
        if (!event.lengthComputable || !event.total) return;
        onProgress(Math.min(100, Math.floor((event.loaded / event.total) * 100)));
      };
    }
    request.onerror = () => {
      onConnectivity?.(false);
      reject(new ApiError("无法连接后端服务：服务可能已重启或停止，请刷新页面重试"));
    };
    request.onload = () => {
      onConnectivity?.(true);
      const text = request.responseText;
      if (request.status < 200 || request.status >= 300) {
        reject(buildApiError(request.status, text, url));
        return;
      }
      let payload: any = null;
      if (text) {
        try { payload = JSON.parse(text); } catch { payload = text; }
      }
      resolve(payload as T);
    };
    request.send(file);
  });
}
