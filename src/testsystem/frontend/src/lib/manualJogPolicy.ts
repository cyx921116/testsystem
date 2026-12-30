export const CONTINUOUS_JOG_LIMIT_MM = 30;

/** 连续点动单段距离：约 250ms 行程（最小 0.5mm），末段截到剩余行程并按厘米百分位消除浮点尾差。 */
export function continuousJogSegment(feedMmMin: number, sentMm: number, limitMm = CONTINUOUS_JOG_LIMIT_MM): number {
  const sentCents = Math.round(sentMm * 100);
  const limitCents = Math.round(limitMm * 100);
  if (limitCents <= sentCents) return 0;
  const raw = Number.isFinite(feedMmMin) ? Math.max(0.5, Math.round(((feedMmMin / 60) * 0.25) * 10) / 10) : 0.5;
  const stepCents = Math.round(raw * 100);
  return Math.min(stepCents, limitCents - sentCents) / 100;
}

export function addJogDistance(sentMm: number, distanceMm: number): number {
  return Math.round((sentMm + distanceMm) * 100) / 100;
}
