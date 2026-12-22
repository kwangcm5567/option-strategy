/** 期权贵不贵的唯一结论：两项比较方向一致才下判断，否则算适中。 */
export function ivVerdict(ivRank, ivHvRatio) {
  if (ivRank == null || ivHvRatio == null) return 'neutral';
  if (ivRank >= 60 && ivHvRatio >= 1.05) return 'rich';
  if (ivRank <= 30 && ivHvRatio <= 0.95) return 'cheap';
  return 'neutral';
}
