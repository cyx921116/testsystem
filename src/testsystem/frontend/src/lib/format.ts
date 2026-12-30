/** 展示与解析工具：时间/时长/值格式化、JSON 输入解析、智能类型转换。 */

/** 深拷贝（流程草稿编辑等场景避免共享引用）。 */
export function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

/** ISO 时间戳 → 本地时间字符串；非法值原样返回。 */
export function formatTime(value: unknown): string {
  if (!value) return "—";
  const date = new Date(String(value));
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString("zh-CN", { hour12: false });
}

/** 毫秒时长 → “123 ms” / “1.23 s”。 */
export function formatDuration(value: unknown): string {
  const ms = Number(value || 0);
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(2)} s`;
}

/** 秒数 → 可读时长（如 2 天 3 小时 / 5 分钟 / 42 秒）。 */
export function formatUptime(seconds: unknown): string {
  const total = Number(seconds) || 0;
  if (total >= 86400) return `${Math.floor(total / 86400)} 天 ${Math.floor((total % 86400) / 3600)} 小时`;
  if (total >= 3600) return `${Math.floor(total / 3600)} 小时 ${Math.floor((total % 3600) / 60)} 分钟`;
  if (total >= 60) return `${Math.floor(total / 60)} 分钟`;
  return `${total} 秒`;
}

/** 文件大小 → 可读文本。 */
export function formatFileSize(size: number): string {
  if (size >= 1048576) return `${(size / 1048576).toFixed(1)} MB`;
  if (size >= 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${size} B`;
}

/** 展示值格式化：空值显示为 —，对象转 JSON 字符串。 */
export function displayValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

/** 测试项里一个长操作的进度：标签（烧录 / 机器升级…）、百分比、阶段说明。 */
export interface StepProgress {
  label: string;
  percent: number;
  detail: string;
}

const STEP_PROGRESS_PATTERN = /^(\S+?) (\d{1,3})%：([\s\S]*)$/;

/**
 * 解析测试项 message 里的进度前缀「<标签> 45%：<阶段>」。
 * 执行器把烧录、机器固件升级、SD 卡上传的进度写进正在执行的测试项 message，生产页据此画进度条；
 * 不是这个格式（测试通过 / 失败原因等）返回 null。
 */
export function parseStepProgress(message: unknown): StepProgress | null {
  const match = String(message ?? "").match(STEP_PROGRESS_PATTERN);
  if (!match) return null;
  const percent = Number(match[2]);
  if (percent > 100) return null;
  return { label: match[1], percent, detail: match[3] };
}

/** MES 上传状态 → 中文文案。 */
export function mesStatusText(status: string | undefined): string {
  return ({ PENDING: "待上传", UPLOADING: "上传中", SUCCESS: "上传成功", FAILED: "上传失败" } as Record<string, string>)[status || ""] || "未生成";
}

/** 角色 → 中文名。 */
export function roleText(role: string | undefined): string {
  return { admin: "管理员", engineer: "工程师", operator: "操作工" }[role ?? ""] ?? "操作工";
}

/** 解析 JSON 输入框，失败时抛出带字段名的可读错误。 */
export function parseJsonField(value: string, label: string): any {
  try { return JSON.parse(value); } catch (error) { throw new Error(`${label} JSON 格式错误：${(error as Error).message}`); }
}

/** 智能取值：数字/true/false/null 文本转对应类型，其余保持字符串。 */
export function parseSmartValue(value: unknown): unknown {
  if (typeof value !== "string") return value;
  const text = value.trim();
  if (/^-?\d+(\.\d+)?$/.test(text)) return Number(text);
  if (text === "true") return true;
  if (text === "false") return false;
  if (text === "null") return null;
  return value;
}

/** 下载文本内容为文件（通讯日志/执行日志/报告导出共用）。 */
export function downloadText(filename: string, text: string) {
  const blob = new Blob([text || "（空）"], { type: "text/plain;charset=utf-8" });
  downloadBlob(filename, blob);
}

/** 下载二进制内容为文件（Excel 导出等）：延迟回收临时 URL，避免浏览器还没开始下载就失效。 */
export function downloadBlob(filename: string, blob: Blob) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.style.display = "none";
  document.body.appendChild(link);
  try {
    link.click();
  } finally {
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  }
}

/** 导出文件名用本地时区时间戳（carvera-comm-2026-01-01-12-00-00.log，避免 UTC 与本地跨日错位）。 */
export function fileTimestamp(): string {
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}-${pad(now.getHours())}-${pad(now.getMinutes())}-${pad(now.getSeconds())}`;
}
