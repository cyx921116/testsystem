/** 产品主索引的统一选项来源：全系统的产品下拉都用这一份口径。
 *
 * 三个来源合并去重排序：
 * - MES 主数据（本地手建 + MES 云端同步，`GET /api/mes/products`，登录即可）
 * - 固件仓登记时填写的 product_model
 * - 测试流程绑定的 product_model
 *
 * 现场顺序通常是「先配产品 → 再登记固件/建流程」，固件仓和流程里的型号大多已
 * 在主数据里；这里做并集是为了产品主数据还没同步时也能从已登记数据里索引出来。
 */
import { data } from "../stores/data";
import type { MasterItem } from "./types";

/** 从 MES 主数据行取产品型号（MasterItem.code 即产品型号）。 */
function masterCodes(): string[] {
  return (data.master.products as MasterItem[])
    .map((item) => (item.code || "").trim())
    .filter(Boolean);
}

/** 收集一组对象里的产品型号（字段缺失/空白跳过）。 */
function collectModels<T extends Record<string, any>>(items: T[], field: keyof T & string, into: Set<string>): void {
  for (const item of items || []) {
    const model = String(item?.[field] ?? "").trim();
    if (model) into.add(model);
  }
}

/** 统一产品型号选项（去重 + 排序）。传入的来源都可选：没加载的数据源自动跳过。 */
export function unifiedProductOptions(sources: {
  firmware?: { product_model?: string }[] | null;
  scripts?: { product_model?: string }[] | null;
} = {}): string[] {
  const models = new Set<string>();
  for (const code of masterCodes()) models.add(code);
  if (sources.firmware) collectModels(sources.firmware, "product_model", models);
  if (sources.scripts) collectModels(sources.scripts, "product_model", models);
  return [...models].sort((a, b) => a.localeCompare(b));
}

/** 产品的展示文案：主数据里有名称的显示「型号 · 名称」，否则只显示型号。 */
export function productLabel(model: string): string {
  const code = (model || "").trim();
  const match = (data.master.products as MasterItem[]).find((item) => item.code === code);
  return match ? `${code} · ${match.name}` : code;
}
