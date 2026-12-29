const INTEGER_PATTERN = /^[+-]?\d+$/;
const DECIMAL_PATTERN = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/;

export function isCompleteNumericText(raw: string, integer = false): boolean {
  const text = raw.trim();
  if (!text) return false;
  if (integer) return INTEGER_PATTERN.test(text) && Number.isFinite(Number(text));
  return DECIMAL_PATTERN.test(text) && Number.isFinite(Number(text));
}

export function parseNumericText(raw: string, integer = false): number | "" {
  const text = raw.trim();
  if (!isCompleteNumericText(text, integer)) return "";
  return Number(text);
}

export function formatNumericValue(value: unknown, _integer = false): string {
  if (value === null || value === undefined || value === "") return "";
  return String(value);
}
