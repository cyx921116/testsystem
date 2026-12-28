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

function isResolvedChart(v: unknown): v is ResolvedItemChart {
  if (!v || typeof v !== "object") return false;
  const o = v as Partial<ResolvedItemChart>;
  return typeof o.title === "string" && Array.isArray(o.series) && o.series.length > 0 && Array.isArray(o.x_labels);
}

/** 提取测试项打印里的通用曲线：按曲线标题去重，保留最后一次生成的数据。 */
export function extractItemCharts(item: { prints?: Array<{ label?: unknown; value?: unknown }> }): ResolvedItemChart[] {
  const byTitle = new Map<string, ResolvedItemChart>();
  for (const entry of item.prints || []) {
    if (String(entry.label ?? "") !== ITEM_CHART_PRINT_LABEL) continue;
    try {
      const parsed: unknown = JSON.parse(String(entry.value ?? ""));
      if (isResolvedChart(parsed)) byTitle.set(parsed.title, parsed);
    } catch {
      // 非曲线 JSON 忽略
    }
  }
  return Array.from(byTitle.values());
}

export function visibleItemPrints<T extends { label?: unknown }>(prints: T[] | undefined): T[] {
  return (prints || []).filter((entry) => String(entry.label ?? "") !== ITEM_CHART_PRINT_LABEL);
}
