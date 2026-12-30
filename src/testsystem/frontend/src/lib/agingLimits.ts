/** 老化停机条件阈值映射：上限取最严（最小）的 usl，下限取最严（最大）的 lsl，未知算子忽略。 */
export interface MetricLimit {
  operator: string;
  value: number;
}

export interface MetricLimits {
  lsl: number | null;
  usl: number | null;
}

const USL_OPERATORS = new Set(["lte", "lt", "<=", "<"]);
const LSL_OPERATORS = new Set(["gte", "gt", ">=", ">"]);

export function limitsOf(metric: { limits?: MetricLimit[] } | null | undefined): MetricLimits {
  let lsl: number | null = null;
  let usl: number | null = null;
  for (const limit of metric?.limits ?? []) {
    if (!limit || typeof limit.operator !== "string" || !Number.isFinite(limit.value)) continue;
    const op = limit.operator.trim().toLowerCase();
    if (USL_OPERATORS.has(op)) usl = usl === null ? limit.value : Math.min(usl, limit.value);
    else if (LSL_OPERATORS.has(op)) lsl = lsl === null ? limit.value : Math.max(lsl, limit.value);
  }
  return { lsl, usl };
}
