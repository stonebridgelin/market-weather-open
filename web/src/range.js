// S6 历史页的区间计算。下标一律指"有实际数据行的交易日"，只为画分界线而加入的日期不在其中。
export const MIN_SPAN = 3
export const PRESETS = [['m1', 21], ['m3', 63], ['m6', 126], ['y1', 252], ['all', Infinity]]

const clamp = (x, low, high) => Math.max(low, Math.min(high, x))

// 起止日期 → [首下标, 末下标]；区间内没有交易日时末下标小于首下标。
export function indexRange(days, from, to) {
  const lo = from ? days.findIndex(day => day >= from) : 0
  const hi = to ? days.findLastIndex(day => day <= to) : days.length - 1
  return [lo < 0 ? days.length : lo, hi]
}

// 拖选：图上起止日期（可能是分界日期、可能反向）内的首末交易日；少于 MIN_SPAN 个视为误触。
export function selectRange(days, first, second) {
  const [from, to] = first <= second ? [first, second] : [second, first]
  const [lo, hi] = indexRange(days, from, to)
  return hi - lo + 1 >= MIN_SPAN ? [lo, hi] : null
}

export function presetRange(length, count) {
  return [Math.max(0, length - count), length - 1]
}

// 拖左端或右端：两端靠近时至少保留 MIN_SPAN 个交易日。
export function moveStart(lo, hi, target, length) {
  const start = clamp(target, 0, Math.max(0, hi - MIN_SPAN + 1))
  return [start, Math.max(hi, Math.min(length - 1, start + MIN_SPAN - 1))]
}

export function moveEnd(lo, hi, target, length) {
  const end = clamp(target, Math.min(length - 1, lo + MIN_SPAN - 1), length - 1)
  return [Math.min(lo, Math.max(0, end - MIN_SPAN + 1)), end]
}

// 整体移动：交易日数不变，到两头即停。
export function shiftRange(lo, hi, delta, length) {
  const step = clamp(delta, -lo, length - 1 - hi)
  return [lo + step, hi + step]
}
