/** 控制台的展示工具：数字 / 百分比 / 时长 / 时刻的格式化，终端状态文案，与上期的对比。 */
import type { TerminalState } from "./types";

/** 整数：千分位；null / undefined 显示为 “—”（“还没有数据”和 0 不是一回事）。 */
export function fmtInt(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return Math.round(value).toLocaleString("zh-CN");
}

/** 百分比：接口给的是 0~100 的数值，保留一位小数；分母为 0（null）显示 “—”。 */
export function fmtPct(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return `${value >= 100 ? "100" : value.toFixed(digits)}%`;
}

/** 小数（均值 / 西格玛 / Cpk）：有效位数够了就少留几位。 */
export function fmtNum(value: number | null | undefined, digits = 3): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return Number(value.toFixed(digits)).toString();
}

/** 小时数 → “2.5 小时”“12 分钟”“不到 1 分钟”：不足 1 小时按分钟说（刚开机不久不该显示“0.0 小时”）。没有时长就是“0 小时”。 */
export function fmtHours(hours: number | null | undefined): string {
  if (hours === null || hours === undefined || Number.isNaN(hours)) return "—";
  if (hours <= 0) return "0 小时";
  if (hours < 1 / 60) return "不到 1 分钟";
  if (hours < 1) return `${Math.round(hours * 60)} 分钟`;
  return `${fmtNum(hours, hours < 10 ? 1 : 0)} 小时`;
}

/** 同上的短写法（指标卡里两个数并排放时用）：“2.5 小时”“12 分”“<1 分”“0 分”。 */
export function fmtHoursShort(hours: number | null | undefined): string {
  if (hours === null || hours === undefined || Number.isNaN(hours)) return "—";
  if (hours <= 0) return "0 分";
  if (hours < 1 / 60) return "<1 分";
  if (hours < 1) return `${Math.round(hours * 60)} 分`;
  return `${fmtNum(hours, hours < 10 ? 1 : 0)} 小时`;
}

/** 秒 → “1.25 小时”“35 分钟”“42 秒”。 */
export function fmtSeconds(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "—";
  if (seconds >= 3600) return `${(seconds / 3600).toFixed(seconds >= 36000 ? 1 : 2)} 小时`;
  if (seconds >= 60) return `${Math.round(seconds / 60)} 分钟`;
  return `${Math.round(seconds)} 秒`;
}

/** 毫秒 → “820 ms”“1.24 s”“3.5 分钟”。 */
export function fmtMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || Number.isNaN(ms)) return "—";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(ms < 10000 ? 2 : 1)} s`;
  return `${(ms / 60000).toFixed(1)} 分钟`;
}

/** 字节数 → 可读大小。 */
export function fmtBytes(size: number | null | undefined): string {
  if (size === null || size === undefined) return "—";
  if (size >= 1024 * 1024 * 1024) return `${(size / 1024 / 1024 / 1024).toFixed(2)} GB`;
  if (size >= 1024 * 1024) return `${(size / 1024 / 1024).toFixed(1)} MB`;
  if (size >= 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${size} B`;
}

function formatWithOffset(date: Date, offsetMinutes: number, withDate: boolean): string {
  const shifted = new Date(date.getTime() + offsetMinutes * 60000);
  const pad = (n: number) => String(n).padStart(2, "0");
  const clock = `${pad(shifted.getUTCHours())}:${pad(shifted.getUTCMinutes())}:${pad(shifted.getUTCSeconds())}`;
  return withDate ? `${shifted.getUTCFullYear()}/${pad(shifted.getUTCMonth() + 1)}/${pad(shifted.getUTCDate())} ${clock}` : clock;
}

/** ISO 时刻 → 本地时间（年-月-日 时:分:秒）；给了 offsetMinutes 时按该产线时区偏移渲染；空值 “—”。 */
export function fmtTime(value: string | null | undefined, offsetMinutes?: number | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  if (typeof offsetMinutes === "number" && Number.isFinite(offsetMinutes)) return formatWithOffset(date, offsetMinutes, true);
  return date.toLocaleString("zh-CN", { hour12: false });
}

/** ISO 时刻 → 只留时分秒（实时列表、滚动结果用）。 */
export function fmtClock(value: string | null | undefined, offsetMinutes?: number | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  if (typeof offsetMinutes === "number" && Number.isFinite(offsetMinutes)) return formatWithOffset(date, offsetMinutes, false);
  return date.toLocaleTimeString("zh-CN", { hour12: false });
}

/** 几秒之前：“刚刚”“12 秒前”“3 分钟前”“2 小时前”（秒数取整，不出现“9.648 秒前”）。 */
export function fmtAgo(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds)) return "—";
  const whole = Math.floor(Math.max(seconds, 0));
  if (whole < 5) return "刚刚";
  if (whole < 60) return `${whole} 秒前`;
  if (whole < 3600) return `${Math.floor(whole / 60)} 分钟前`;
  return `${Math.floor(whole / 3600)} 小时前`;
}

/** 截断长文本（超长内容不把面板撑破）：按字符宽度近似，中文算两个。 */
export function clip(text: string, max: number): string {
  let width = 0;
  for (let index = 0; index < text.length; index += 1) {
    width += text.charCodeAt(index) > 255 ? 2 : 1;
    if (width > max) return `${text.slice(0, index)}…`;
  }
  return text;
}

export const STATE_TEXT: Record<TerminalState, string> = {
  offline: "离线",
  testing: "在测",
  aging: "老化",
  debug: "调试",
  flash: "烧录",
  idle: "空闲",
};

export const REPAIR_RESULT_TEXT: Record<string, string> = { FIXED: "已修复", SCRAP: "报废", PENDING: "处理中" };

/** 状态代码 → 中文（时间线、追溯明细里的结果标签）。维修结果的 PENDING 是“处理中”，见 REPAIR_RESULT_TEXT。 */
export const STATUS_TEXT: Record<string, string> = {
  PASS: "通过", FAIL: "失败", FAILED: "失败", ERROR: "出错", BLOCKED: "已拦截", DENIED: "已拒绝",
  RUNNING: "进行中", QUEUED: "排队中", ABORTED: "已中止", STOPPED: "已中止", DONE: "完成", COMPLETED: "完成",
  OK: "正常", SUCCESS: "成功", ALLOWED: "放行",
};

/** 状态代码的文字：认识的翻译，不认识的原样显示。 */
export function statusText(value: string | null | undefined): string {
  if (!value) return "";
  return STATUS_TEXT[String(value).toUpperCase()] ?? String(value);
}

export const RANGE_TEXT: Record<string, string> = { today: "今日", "24h": "近 24 小时", "7d": "近 7 天", "30d": "近 30 天" };

/** 与上一周期的差：百分数用百分点（pp），计数用百分比。没有上期数据时返回空串（不显示）。 */
export function deltaText(current: number | null | undefined, previous: number | null | undefined, points = false): string {
  if (current === null || current === undefined || previous === null || previous === undefined) return "";
  if (points) {
    const diff = current - previous;
    return diff === 0 ? "持平" : `${diff > 0 ? "▲" : "▼"} ${Math.abs(diff).toFixed(1)} pp`;
  }
  if (previous === 0) return current === 0 ? "持平" : "新";
  const diff = ((current - previous) / previous) * 100;
  return diff === 0 ? "持平" : `${diff > 0 ? "▲" : "▼"} ${Math.abs(diff).toFixed(1)}%`;
}

/** 统计区间的说明文字：“12-06 00:00 ~ 12-13 00:00”。 */
export function periodText(since: string, until: string): string {
  const format = (value: string) => {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString("zh-CN", { hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  };
  return `${format(since)} ~ ${format(until)}`;
}

/** 面板上的“最近刷新”说明：有数据时是时刻，还没有数据时提示正在等第一次结果。 */
export function fmtStamp(updatedAt: number | null | undefined): string {
  if (!updatedAt) return "等待第一次刷新";
  return `更新于 ${new Date(updatedAt).toLocaleTimeString("zh-CN", { hour12: false })}`;
}

export type Tone = "up" | "down" | "warn" | "flat";

/**
 * 与上一周期的对比：文字（“▲ 1.2 pp”“▼ 3.4%”“持平”“新”）和它代表的颜色。
 * 比率类用百分点（``points``）；``goodWhenUp`` 为 false 时数值上升是坏事（不良数、失败数），颜色反过来。
 */
export function deltaTone(
  current: number | null | undefined, previous: number | null | undefined, points = false, goodWhenUp = true,
): { delta: string; tone: Tone } {
  const text = deltaText(current, previous, points);
  let tone: Tone = "flat";
  if (text.startsWith("▲")) tone = goodWhenUp ? "up" : "down";
  else if (text.startsWith("▼")) tone = goodWhenUp ? "down" : "up";
  else if (text === "新") tone = "warn";
  return { delta: text, tone };
}
