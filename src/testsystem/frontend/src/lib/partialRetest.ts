import type { ChainItem } from "./types";

export interface PartialTargetOption {
  item_id: string;
  node_id?: string;
  name: string;
  status?: string;
  index?: number;
}

export function rowIdentity(item: { item_id?: string | null; path?: string | null; node_id?: string | null; name?: string }): string {
  return String(item.item_id || item.path || item.node_id || item.name || "");
}

export function fromNonSkipCount(options: Array<{ status?: string }>, startIndex: number): number {
  if (!options.length) return 0;
  const start = Math.max(0, Math.min(startIndex >= 0 ? startIndex : 0, options.length - 1));
  return options.slice(start).filter((option) => option.status !== "SKIP").length;
}

export function nonPassIdsFrom(options: PartialTargetOption[], targetItemId: string): string[] {
  const found = options.findIndex((option) => option.item_id === targetItemId);
  const start = found >= 0 ? found : 0;
  const candidates = options
    .slice(start)
    .filter((option) => option.status !== "SKIP" && option.status !== "PASS")
    .map((option) => option.item_id);
  if (candidates.length) return candidates;
  return targetItemId ? [targetItemId] : [];
}

export function defaultFocusItemId(input: {
  firstFailureId?: string;
  chainItems?: ChainItem[] | null;
  fallbackIdentities: string[];
}): string {
  if (input.firstFailureId) return input.firstFailureId;
  const chainItems = input.chainItems || [];
  const untested = chainItems.find((item) => item.untested && item.status !== "SKIP");
  if (untested) return untested.item_id;
  const failed = chainItems.find((item) => item.status === "FAIL");
  if (failed) return failed.item_id;
  return input.fallbackIdentities[0] || "";
}
