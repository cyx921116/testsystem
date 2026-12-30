/** 测试项通用曲线在 prints 里的专用标签（与后端 item_charts.ITEM_CHART_PRINT_LABEL 一致）。 */
export const ITEM_CHART_PRINT_LABEL = "__item_chart__";

export interface ItemChartSeriesConfig {
  name?: string;
  values?: unknown;
  color?: string;
}

export interface ItemChartSpec {
  title?: string;
  y_unit?: string;
  x_title?: string;
  x_labels?: unknown;
  auto_open?: boolean;
  ref_lines?: unknown[];
  series?: (string | ItemChartSeriesConfig)[];
}

export interface ResolvedItemChartSeries {
  name: string;
  points: (number | null)[];
  color: string;
}

export interface ResolvedItemChartRefLine {
  value: number;
  label: string;
  color: string;
}

export interface ResolvedItemChart {
  title: string;
  y_unit: string;
  x_title: string;
  auto_open: boolean;
  x_labels: string[];
  ref_lines: ResolvedItemChartRefLine[];
  series: ResolvedItemChartSeries[];
}

const DEFAULT_COLORS = ["#22c55e", "#38bdf8", "#f59e0b", "#e879f9", "#ef4444", "#a78bfa"];

function isFiniteNumber(v: unknown): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

export function isResolvedChart(v: unknown): v is ResolvedItemChart {
  if (!v || typeof v !== "object" || Array.isArray(v)) return false;
  const o = v as Partial<ResolvedItemChart>;
  if (typeof o.title !== "string" || !Array.isArray(o.x_labels)) return false;
  if (!Array.isArray(o.series) || o.series.length === 0) return false;
  for (const s of o.series) {
    if (!s || typeof s !== "object" || typeof s.name !== "string" || !Array.isArray(s.points)) return false;
    if (!s.points.every((p) => p === null || isFiniteNumber(p))) return false;
  }
  if (o.ref_lines !== undefined) {
    if (!Array.isArray(o.ref_lines)) return false;
    for (const r of o.ref_lines) {
      if (!r || typeof r !== "object" || !isFiniteNumber(r.value) || typeof r.label !== "string") return false;
    }
  }
  return true;
}

function normalizeItemChart(raw: unknown): ResolvedItemChart | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const o = raw as Record<string, unknown>;
  if (typeof o.title !== "string" || !Array.isArray(o.x_labels) || !Array.isArray(o.series)) return null;
  const series: ResolvedItemChartSeries[] = [];
  o.series.forEach((entry, index) => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) return;
    const s = entry as Record<string, unknown>;
    if (typeof s.name !== "string" || !Array.isArray(s.points)) return;
    const points: (number | null)[] = [];
    for (const p of s.points) {
      if (p === null) points.push(null);
      else if (isFiniteNumber(p)) points.push(p);
    }
    series.push({
      name: s.name,
      points,
      color: typeof s.color === "string" && s.color ? s.color : DEFAULT_COLORS[index % DEFAULT_COLORS.length],
    });
  });
  if (!series.length) return null;
  const refLines: ResolvedItemChartRefLine[] = [];
  if (Array.isArray(o.ref_lines)) {
    o.ref_lines.forEach((entry) => {
      if (!entry || typeof entry !== "object" || Array.isArray(entry)) return;
      const r = entry as Record<string, unknown>;
      if (!isFiniteNumber(r.value) || typeof r.label !== "string") return;
      refLines.push({
        value: r.value,
        label: r.label,
        color: typeof r.color === "string" && r.color ? r.color : "#f59e0b",
      });
    });
  }
  const candidate: ResolvedItemChart = {
    title: o.title,
    y_unit: typeof o.y_unit === "string" ? o.y_unit : "",
    x_title: typeof o.x_title === "string" ? o.x_title : "",
    auto_open: Boolean(o.auto_open),
    x_labels: o.x_labels.map((label) => (typeof label === "string" ? label : String(label ?? ""))),
    ref_lines: refLines,
    series,
  };
  return isResolvedChart(candidate) ? candidate : null;
}

/** 提取测试项打印里的通用曲线：畸形图表 / 序列 / 参考线过滤掉，按曲线标题去重并保留最后一次生成的数据。 */
export function extractItemCharts(item: { prints?: Array<{ label?: unknown; value?: unknown }> } | null | undefined): ResolvedItemChart[] {
  const byTitle = new Map<string, ResolvedItemChart>();
  const prints = item && Array.isArray(item.prints) ? item.prints : [];
  for (const entry of prints) {
    if (!entry || typeof entry !== "object" || String(entry.label ?? "") !== ITEM_CHART_PRINT_LABEL) continue;
    try {
      const parsed: unknown = JSON.parse(String(entry.value ?? ""));
      const chart = normalizeItemChart(parsed);
      if (chart) byTitle.set(chart.title, chart);
    } catch {
      // 非曲线 JSON 忽略
    }
  }
  return Array.from(byTitle.values());
}

export function visibleItemPrints<T extends { label?: unknown }>(prints: T[] | undefined): T[] {
  return (prints || []).filter((entry) => String(entry.label ?? "") !== ITEM_CHART_PRINT_LABEL);
}

/** 折线图 Y 轴范围：循环统计有限数值（含参考线）并留边距，避免大数组展开触发 Maximum call stack。 */
export function chartDomain(
  series: ReadonlyArray<{ points?: unknown }> | null | undefined,
  refLines?: ReadonlyArray<{ value?: unknown }> | null,
): { min: number; max: number } {
  let min = 0;
  let max = 0;
  for (const s of series || []) {
    if (!s || !Array.isArray(s.points)) continue;
    for (const p of s.points) {
      if (!isFiniteNumber(p)) continue;
      if (p < min) min = p;
      if (p > max) max = p;
    }
  }
  for (const r of refLines || []) {
    const value = r?.value;
    if (!isFiniteNumber(value)) continue;
    if (value < min) min = value;
    if (value > max) max = value;
  }
  if (min === max && min === 0) return { min: -1, max: 1 };
  if (min === max) {
    const pad = Math.abs(min) * 0.2 || 1;
    return { min: min - pad, max: max + pad };
  }
  const pad = (max - min) * 0.12;
  return { min: min - pad, max: max + pad };
}

/** 大序列抽样下标：保留首尾、全局极值点与等距点，控制 SVG polyline 点数。 */
export function sampleIndices(points: ArrayLike<number | null> | null | undefined, maxPoints = 1200): number[] {
  const list: ArrayLike<number | null> = points ?? [];
  const length = list.length;
  if (length <= 0) return [];
  if (length <= maxPoints || maxPoints < 3) return Array.from({ length }, (_, i) => i);
  const keep = new Set<number>([0, length - 1]);
  const step = (length - 1) / (maxPoints - 1);
  for (let i = 0; i < maxPoints; i += 1) keep.add(Math.round(i * step));
  let minIdx = -1;
  let maxIdx = -1;
  let lo = Infinity;
  let hi = -Infinity;
  for (let i = 0; i < length; i += 1) {
    const v = list[i];
    if (!isFiniteNumber(v)) continue;
    if (v < lo) { lo = v; minIdx = i; }
    if (v > hi) { hi = v; maxIdx = i; }
  }
  if (minIdx >= 0) keep.add(minIdx);
  if (maxIdx >= 0) keep.add(maxIdx);
  return Array.from(keep).sort((a, b) => a - b);
}
