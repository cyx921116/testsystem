/** 报告测试项展示格式化：压缩状态 JSON、打印分组折叠、长摘要断句、断言按判据分组。 */

export interface ReportPrintLike {
  label?: unknown;
  value?: unknown;
  attempt?: unknown;
}

export interface ReportPrintBlock {
  key: string;
  kind: "summary" | "points" | "prompt" | "normal";
  title: string;
  lines: string[];
}

export interface AssertionGroupRow {
  key: string;
  label: string;
  expr: string;
  criterion: string;
  count: number;
  passedCount: number;
  failCount: number;
  actualRange: string;
  allPassed: boolean;
}

const HIDDEN_PRINT_LABELS = new Set(["__item_chart__", "误差曲线图"]);
const AXES = ["X", "Y", "Z", "U", "W"];

const OP_SYMBOLS: Record<string, string> = {
  equals: "=",
  not_equals: "≠",
  contains: "包含",
  not_contains: "不包含",
  regex: "匹配",
  gt: ">",
  gte: "≥",
  lt: "<",
  lte: "≤",
  between: "∈",
  truthy: "为真",
  exists: "非空",
};

export function parseMaybeJson(value: unknown): unknown {
  if (typeof value !== "string") return value;
  const text = value.trim();
  if ((text.startsWith("{") && text.endsWith("}")) || (text.startsWith("[") && text.endsWith("]"))) {
    try {
      return JSON.parse(text) as unknown;
    } catch {
      return value;
    }
  }
  return value;
}

function isMachineStatus(value: unknown): value is Record<string, unknown> {
  return (
    !!value
    && typeof value === "object"
    && !Array.isArray(value)
    && typeof (value as Record<string, unknown>).state === "string"
    && (Array.isArray((value as Record<string, unknown>).mpos) || typeof (value as Record<string, unknown>).raw === "string")
  );
}

function formatNum(value: unknown): string {
  const n = Number(value);
  return Number.isFinite(n) ? String(n) : String(value ?? "");
}

export function formatMachineStatus(value: Record<string, unknown>): string {
  const parts = [`状态 ${String(value.state)}`];
  if (Array.isArray(value.mpos) && value.mpos.length) {
    const coords = value.mpos.slice(0, 3).map((v, i) => `${AXES[i] || i}=${formatNum(v)}`);
    parts.push(`MPos ${coords.join(", ")}`);
  }
  return parts.join(" · ");
}

export function isNumericValue(value: unknown): boolean {
  if (typeof value === "number") return Number.isFinite(value);
  if (typeof value !== "string") return false;
  const text = value.trim();
  return text !== "" && /^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/.test(text) && Number.isFinite(Number(text));
}

function formatShort(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value)) return `[${value.map(formatShort).join(", ")}]`;
  if (typeof value === "object") {
    const text = JSON.stringify(value);
    return text.length > 80 ? `${text.slice(0, 80)}…` : text;
  }
  return String(value);
}

export function formatReportActual(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  const parsed = parseMaybeJson(value);
  if (parsed === null || parsed === undefined || parsed === "") return "—";
  if (isMachineStatus(parsed)) return formatMachineStatus(parsed);
  if (Array.isArray(parsed)) {
    const full = formatShort(parsed);
    if (full.length <= 120) return full;
    return `[${parsed.slice(0, 4).map(formatShort).join(", ")} …]（共 ${parsed.length} 项）`;
  }
  if (typeof parsed === "object") {
    const entries = Object.entries(parsed as Record<string, unknown>);
    const scalars = entries
      .filter(([, v]) => v === null || ["string", "number", "boolean"].includes(typeof v))
      .slice(0, 3)
      .map(([k, v]) => `${k}=${formatShort(v)}`);
    if (!scalars.length) return `对象（${entries.length} 个字段）`;
    return entries.length > 3 ? `${scalars.join("，")} 等 ${entries.length} 个字段` : scalars.join("，");
  }
  return String(parsed);
}

/** 期望值展示：空值返回空串（界面据此不显示“期望”标签）。 */
export function formatReportExpected(value: unknown): string {
  if (value === null || value === undefined || value === "") return "";
  const parsed = parseMaybeJson(value);
  if (parsed === null || parsed === undefined || parsed === "") return "";
  if (Array.isArray(parsed)) return formatShort(parsed);
  return formatReportActual(parsed);
}

/** 整项期望值：实测是机器状态快照时不存在对应单一判据，不显示残留的旧期望值。 */
export function formatItemExpected(item: { actual?: unknown; expected?: unknown }): string {
  const actual = parseMaybeJson(item.actual);
  if (isMachineStatus(actual)) return "";
  return formatReportExpected(item.expected);
}

/** 长摘要按中文分号/句号/换行断句，避免一整段连成一坨。 */
export function summarySentences(text: unknown): string[] {
  const raw = String(text ?? "").trim();
  if (!raw) return [];
  const parts = raw.split(/[；。\n]+/).map((s) => s.trim()).filter(Boolean);
  return parts.length ? parts : [raw];
}

function isPointLabel(label: string): boolean {
  return label.includes("逐点") || label.includes("走位记录") || label.includes("采样记录");
}

function isPromptLabel(label: string): boolean {
  return label === "人工确认" || label === "手动点动调节" || label === "人工输入" || label.startsWith("运行收尾");
}

function isSummaryLabel(label: string): boolean {
  if (isPointLabel(label) || isPromptLabel(label)) return false;
  return /拟合|脉冲|校验结果|补偿结果|测量结果|测试结果|回差与局部鼓包|周期纹波|起点.*记录|基准记录/.test(label);
}

function printValueText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "object") return formatReportActual(value);
  return String(value);
}

/** 打印输出整理：结果/指标摘要直接展示并按句分行；逐点记录、操作提示与高频重复项折叠成组。 */
export function buildReportPrintBlocks(prints: ReportPrintLike[] | undefined, attempts = 1): ReportPrintBlock[] {
  const entries = (prints || []).filter((e) => e && typeof e === "object" && !HIDDEN_PRINT_LABELS.has(String(e.label ?? "")));
  const suffixOf = (entry: ReportPrintLike): string => {
    const attempt = Number(entry.attempt || 0);
    return attempts > 1 && attempt ? `（第 ${attempt} 次）` : "";
  };
  const blocks: ReportPrintBlock[] = [];
  const pointGroups = new Map<string, ReportPrintBlock>();
  const otherGroups = new Map<string, ReportPrintBlock[]>();
  const prompts: string[] = [];
  const normalBlocks: ReportPrintBlock[] = [];
  let seq = 0;

  for (const entry of entries) {
    const label = String(entry.label ?? "").trim();
    const text = printValueText(entry.value) + suffixOf(entry);
    const id = seq++;
    if (isPointLabel(label)) {
      let block = pointGroups.get(label);
      if (!block) {
        block = { key: `points-${label}`, kind: "points", title: label || "过程记录", lines: [] };
        pointGroups.set(label, block);
        blocks.push(block);
      }
      block.lines.push(text);
      continue;
    }
    if (isPromptLabel(label)) {
      prompts.push(label ? `${label}：${text}` : text);
      continue;
    }
    if (isSummaryLabel(label)) {
      blocks.push({ key: `sum-${id}`, kind: "summary", title: label || "结果摘要", lines: summarySentences(text) });
      continue;
    }
    const list = otherGroups.get(label) || [];
    list.push({ key: `norm-${id}`, kind: "normal", title: label, lines: [label ? `${label}：${text}` : text] });
    otherGroups.set(label, list);
  }

  for (const block of pointGroups.values()) {
    block.title = `${block.title}（${block.lines.length} 条）`;
  }
  for (const [label, list] of otherGroups) {
    if (list.length > 4) {
      blocks.push({
        key: `other-group-${label}`,
        kind: "points",
        title: `${label || "过程记录"}（${list.length} 条）`,
        lines: list.map((b) => b.lines[0]),
      });
    } else {
      normalBlocks.push(...list);
    }
  }
  if (prompts.length) {
    blocks.push({
      key: "prompts",
      kind: "prompt",
      title: `操作提示与收尾记录（${prompts.length} 条）`,
      lines: prompts,
    });
  }
  const order = { summary: 0, normal: 1, points: 2, prompt: 3 };
  return [...blocks, ...normalBlocks].sort((a, b) => order[a.kind] - order[b.kind]);
}

function criterionText(operator: string, expected: unknown): string {
  const sym = OP_SYMBOLS[operator] || operator || "判定";
  if (operator === "truthy" || operator === "exists") return sym;
  if (operator === "between" && Array.isArray(expected) && expected.length === 2) {
    return `∈ [${formatShort(expected[0])}, ${formatShort(expected[1])}]`;
  }
  return `${sym} ${formatShort(expected)}`.trim();
}

interface MutableAssertGroup {
  row: AssertionGroupRow;
  nums: number[];
  allNumeric: boolean;
  others: string[];
}

export function groupItemAssertions(assertions: unknown[] | undefined): AssertionGroupRow[] {
  const groups = new Map<string, MutableAssertGroup>();
  for (const raw of assertions || []) {
    if (!raw || typeof raw !== "object") continue;
    const a = raw as Record<string, unknown>;
    const label = String(a.label ?? "").trim();
    const message = String(a.message ?? "").trim();
    const expr = String(a.expr ?? "").trim();
    const operator = String(a.operator ?? "").trim();
    const criterion = criterionText(operator, a.expected);
    const name = label || message;
    const anonKind = operator === "between"
      ? "区间判定"
      : operator === "equals" || operator === "not_equals"
        ? "相等判定"
        : ["gt", "gte", "lt", "lte"].includes(operator)
          ? "阈值比较"
          : "断言检查";
    const key = name || expr
      ? `${name}|${expr}|${operator}|${JSON.stringify(a.expected ?? null)}`
      : `anon|${operator}|${JSON.stringify(a.expected ?? null)}`;
    const passedRaw = typeof a.passed === "boolean" ? a.passed : typeof a.ok === "boolean" ? a.ok : null;
    let group = groups.get(key);
    if (!group) {
      group = {
        row: {
          key,
          label: name || (expr ? expr : anonKind),
          expr,
          criterion,
          count: 0,
          passedCount: 0,
          failCount: 0,
          actualRange: "",
          allPassed: true,
        },
        nums: [],
        allNumeric: true,
        others: [],
      };
      groups.set(key, group);
    }
    group.row.count += 1;
    if (passedRaw === false) {
      group.row.failCount += 1;
      group.row.allPassed = false;
    } else if (passedRaw === true) {
      group.row.passedCount += 1;
    }
    const av = a.actual;
    if (isNumericValue(av)) {
      group.nums.push(Number(av));
    } else {
      group.allNumeric = false;
      const txt = formatShort(av);
      if (!group.others.includes(txt) && group.others.length < 3) group.others.push(txt);
    }
  }
  const rows: AssertionGroupRow[] = [];
  for (const group of groups.values()) {
    const row = group.row;
    if (group.nums.length) {
      let min = group.nums[0];
      let max = group.nums[0];
      for (const n of group.nums) {
        if (n < min) min = n;
        if (n > max) max = n;
      }
      const numRange = min !== max ? `${formatNum(min)} ~ ${formatNum(max)}` : formatNum(min);
      row.actualRange = group.allNumeric ? numRange : `${numRange}（另含非数值：${group.others.join(" / ")}）`;
    } else {
      row.actualRange = group.others.join(" / ") || "—";
    }
    rows.push(row);
  }
  return rows;
}
