import { askChangeNote, changeAction } from "./changeNote";
import { normalizeChangeNoteHeader } from "./changeNoteQueue";
import { downloadBlob } from "./format";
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

/** 注册后端连通性回调：任何响应到达视为在线，仅真正的网络层失败（fetch 网络 TypeError / XHR onerror）视为离线。 */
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

function baseOrigin(): string {
  return typeof window !== "undefined" && window.location?.origin ? window.location.origin : "http://localhost";
}

export function scoped(url: string): string {
  const base = baseOrigin();
  const parsed = new URL(url, base);
  let changed = false;
  for (const { prefix, query } of scopedQueries) {
    if (!query) continue;
    let prefixPath = new URL(prefix, base).pathname.replace(/\/+$/, "") || "/";
    if (prefixPath !== "/" && prefixPath.endsWith("/")) prefixPath = prefixPath.slice(0, -1);
    const inScope = prefixPath === "/"
      ? parsed.pathname.startsWith("/")
      : parsed.pathname === prefixPath || parsed.pathname.startsWith(`${prefixPath}/`);
    if (!inScope) continue;
    const extra = new URLSearchParams(query.startsWith("?") ? query.slice(1) : query);
    for (const key of new Set(extra.keys())) {
      if (!parsed.searchParams.has(key)) {
        for (const value of extra.getAll(key)) parsed.searchParams.append(key, value);
        changed = true;
      }
    }
  }
  if (!changed) return url;
  if (/^https?:\/\//i.test(url)) return parsed.toString();
  const search = parsed.searchParams.toString();
  return `${parsed.pathname}${search ? `?${search}` : ""}${parsed.hash}`;
}

export interface ApiOptions {
  method?: string;
  body?: unknown;
  /** 变更说明：可直接传 askChangeNote 返回的编码值；若含非 ASCII 或裸 % 会自动安全编码，不会触发二次弹窗（非空时）。 */
  changeNote?: string;
  changeTarget?: string;
  /** 外部取消信号：主动 abort 时原样抛 AbortError，不触发离线回调。 */
  signal?: AbortSignal;
  /** 单次请求超时毫秒数：默认不设超时（避免误杀编译/导入等长请求），仅显式传入正数时启用，超时抛 TimeoutError。 */
  timeoutMs?: number;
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
  if (typeof item === "string") return item;
  if (!item || typeof item !== "object") return String(item ?? "参数不合法");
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

function readableDetail(detail: unknown): string | null {
  if (typeof detail === "string") return detail || null;
  if (Array.isArray(detail)) {
    const text = detail.map(describeValidationError).filter(Boolean).join("；");
    return text || null;
  }
  if (detail && typeof detail === "object") {
    const record = detail as Record<string, unknown>;
    const head = typeof record.message === "string" ? record.message : "";
    const errors = Array.isArray(record.errors) ? record.errors.map(String).filter(Boolean) : [];
    if (head || errors.length) return [head, ...errors].filter(Boolean).join("：");
    try { return JSON.stringify(detail); } catch { return null; }
  }
  return null;
}

/** 把失败响应的文本解析成可读的 ApiError（JSON / 编译错误列表 / 纯文本兜底）。 */
function buildApiError(status: number, text: string, url: string): ApiError {
  let payload: any = null;
  if (text) {
    try { payload = JSON.parse(text); } catch { payload = text; }
  }
  const fallback = `请求失败（HTTP ${status}）`;
  const detailMessage = payload && typeof payload === "object" && "detail" in payload ? readableDetail(payload.detail) : null;
  const message = detailMessage
    || (payload && typeof payload === "object" && typeof payload.message === "string" ? payload.message : "")
    || (typeof payload === "string" ? payload : "")
    || fallback;
  const error = new ApiError(String(message));
  error.status = status;
  if (payload?.detail && typeof payload.detail === "object") error.detail = payload.detail;
  const path = url.split("?")[0];
  if (status === 401 && !["/api/auth/login", "/api/auth/me"].includes(path)) onUnauthorized?.();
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

interface LinkedSignal {
  signal?: AbortSignal;
  timedOut: () => boolean;
  cleanup: () => void;
}

function linkSignal(external?: AbortSignal, timeoutMs?: number): LinkedSignal {
  if (!external && (!timeoutMs || timeoutMs <= 0)) {
    return { signal: external, timedOut: () => false, cleanup: () => undefined };
  }
  const controller = new AbortController();
  let timedOut = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  const forwardAbort = () => controller.abort(external?.reason);
  if (external) {
    if (external.aborted) controller.abort(external.reason);
    else external.addEventListener("abort", forwardAbort, { once: true });
  }
  if (timeoutMs && timeoutMs > 0) {
    timer = setTimeout(() => {
      timedOut = true;
      controller.abort(new DOMException(`请求超时（${timeoutMs} ms）`, "TimeoutError"));
    }, timeoutMs);
  }
  return {
    signal: controller.signal,
    timedOut: () => timedOut,
    cleanup: () => {
      if (timer !== null) clearTimeout(timer);
      external?.removeEventListener("abort", forwardAbort);
    },
  };
}

function isNamedError(error: unknown, name: string): boolean {
  return !!error && typeof error === "object" && (error as { name?: string }).name === name;
}

function abortReason(reason: unknown): unknown {
  if (isNamedError(reason, "AbortError")) return reason;
  return new DOMException("操作已中止", "AbortError");
}

/** fetch 抛出的 TypeError 只有网络层失败才说明服务不可达；header/URL 等构造参数非法的 TypeError 原样抛出。 */
function isNetworkTypeError(error: unknown): boolean {
  if (!(error instanceof TypeError)) return false;
  return !/header|iso-?8859|byte string|invalid url|invalid method|unsupported method|content-length|redirect mode|credentials mode/i.test(error.message);
}

const NETWORK_ERROR_MESSAGE = "无法连接后端服务：服务可能已重启或停止，请刷新页面重试";

async function fetchOrThrow(url: string, init: RequestInit, options: ApiOptions = {}): Promise<Response> {
  const linked = linkSignal(options.signal, options.timeoutMs);
  try {
    const requestInitWithSignal: RequestInit = { credentials: init.credentials || "same-origin", ...init };
    if (linked.signal) requestInitWithSignal.signal = linked.signal;
    const response = await fetch(scoped(url), requestInitWithSignal);
    onConnectivity?.(true);
    return response;
  } catch (error) {
    if (linked.timedOut()) {
      throw isNamedError(error, "TimeoutError") ? error : new DOMException("请求超时", "TimeoutError");
    }
    if (linked.signal?.aborted || options.signal?.aborted) {
      if (isNamedError(error, "AbortError")) throw error;
      const reason = linked.signal?.aborted ? linked.signal.reason : options.signal?.reason;
      throw abortReason(reason ?? error);
    }
    // AbortSignal.timeout 等外部产生的超时/中止错误也原样抛出
    if (isNamedError(error, "AbortError") || isNamedError(error, "TimeoutError")) throw error;
    if (isNetworkTypeError(error)) {
      onConnectivity?.(false);
      throw new ApiError(NETWORK_ERROR_MESSAGE);
    }
    throw error;
  } finally {
    linked.cleanup();
  }
}

function parseJsonText(text: string): unknown {
  if (!text) return null;
  try { return JSON.parse(text); } catch { return text; }
}

export async function api<T = unknown>(url: string, options: ApiOptions = {}): Promise<T> {
  if (options.signal?.aborted) throw abortReason(options.signal.reason);
  const init = requestInit(options);
  const action = changeAction(init.method || "GET", url);
  const headers = init.headers as Record<string, string>;
  if (options.changeNote) {
    headers["X-Change-Note"] = normalizeChangeNoteHeader(options.changeNote);
  } else if (action) {
    const body = options.body as { definition?: { name?: string }; source?: string } | undefined;
    const target = options.changeTarget || body?.definition?.name || body?.source || url.split("?")[0];
    const note = await askChangeNote(action, target);
    if (options.signal?.aborted) throw abortReason(options.signal.reason);
    headers["X-Change-Note"] = normalizeChangeNoteHeader(note);
  }
  const response = await fetchOrThrow(url, init, options);
  const text = await response.text();
  if (!response.ok) throw buildApiError(response.status, text, url);
  return parseJsonText(text) as T;
}

/** 下载二进制响应（Excel 导出等）：错误处理与 api() 一致，成功返回 Blob。 */
export async function apiBlob(url: string, options: ApiOptions = {}): Promise<Blob> {
  const response = await fetchOrThrow(url, requestInit(options), options);
  if (!response.ok) throw buildApiError(response.status, await response.text(), url);
  return response.blob();
}

/** 从 Content-Disposition 提取并净化文件名（支持 RFC 5987 filename*=UTF-8''...，去除路径分隔符、引号与控制字符）。 */
export function downloadFilenameFromHeader(header: string | null, fallbackFilename?: string): string {
  let candidate = "";
  if (header) {
    const extended = /filename\*\s*=\s*([^;]+)/i.exec(header);
    if (extended) {
      let value = extended[1].trim().replace(/^"|"$/g, "");
      const parts = value.split("'");
      if (parts.length >= 3) value = parts.slice(2).join("'");
      try { candidate = decodeURIComponent(value); } catch { candidate = value; }
    }
    if (!candidate) {
      const basic = /filename\s*=\s*(?:"([^"]*)"|([^;]+))/i.exec(header);
      if (basic) candidate = (basic[1] ?? basic[2] ?? "").trim();
    }
  }
  const clean = (raw: string) => raw.replace(/[\\/]/g, "_").replace(/["\x00-\x1f\x7f]/g, "").replace(/^\.+/, "").trim();
  return clean(candidate) || clean(fallbackFilename || "") || "download";
}

/** 下载文件（导出接口）：复用 fetchOrThrow 的凭证/连通性处理与非 2xx 的 buildApiError（不自行跳转页面）。 */
export async function apiDownload(url: string, fallbackFilename?: string): Promise<void> {
  const response = await fetchOrThrow(url, { method: "GET", headers: {} });
  if (!response.ok) throw buildApiError(response.status, await response.text(), url);
  const blob = await response.blob();
  downloadBlob(downloadFilenameFromHeader(response.headers.get("content-disposition"), fallbackFilename), blob);
}

export interface ApiUploadOptions {
  headers?: Record<string, string>;
  signal?: AbortSignal;
  timeoutMs?: number;
}

/**
 * 带上传进度的大文件直传（请求体是文件原始字节）：fetch 拿不到「发出去了多少」，这里用 XMLHttpRequest。
 * 错误处理与 api() 一致（401 全局未授权、422 结构化 detail、网络错误报连通性）；不自动弹变更说明框，由调用方传 headers["X-Change-Note"]。
 */
export function apiUpload<T = unknown>(
  url: string,
  file: Blob,
  onProgress?: (percent: number) => void,
  options: ApiUploadOptions = {},
): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const signal = options.signal;
    if (signal?.aborted) {
      reject(abortReason(signal.reason));
      return;
    }
    const request = new XMLHttpRequest();
    let settled = false;
    const cleanup = () => signal?.removeEventListener("abort", onSignalAbort);
    const fail = (error: unknown) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(error);
    };
    const onSignalAbort = () => {
      if (settled) return;
      try { request.abort(); } catch { /* 中止清理尽力而为 */ }
      fail(abortReason(signal?.reason));
    };
    try {
      request.open("POST", scoped(url));
      for (const [key, value] of Object.entries(options.headers || {})) {
        request.setRequestHeader(key, /^x-change-note$/i.test(key) ? normalizeChangeNoteHeader(value) : value);
      }
      if (options.timeoutMs && options.timeoutMs > 0) request.timeout = options.timeoutMs;
      if (onProgress && request.upload) {
        request.upload.onprogress = (event: ProgressEvent) => {
          if (!event.lengthComputable || !event.total) return;
          onProgress(Math.min(100, Math.floor((event.loaded / event.total) * 100)));
        };
      }
      request.ontimeout = () => {
        fail(new DOMException("上传超时", "TimeoutError"));
      };
      request.onabort = () => {
        fail(abortReason(signal?.reason));
      };
      request.onerror = () => {
        if (settled) return;
        onConnectivity?.(false);
        fail(new ApiError(NETWORK_ERROR_MESSAGE));
      };
      request.onload = () => {
        if (settled) return;
        onConnectivity?.(true);
        const text = request.responseText || "";
        if (request.status < 200 || request.status >= 300) {
          fail(buildApiError(request.status, text, url));
          return;
        }
        settled = true;
        cleanup();
        resolve(parseJsonText(text) as T);
      };
      signal?.addEventListener("abort", onSignalAbort, { once: true });
      request.send(file);
    } catch (error) {
      fail(error);
    }
  });
}
