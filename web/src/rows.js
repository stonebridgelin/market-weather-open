// 样稿：历史页与今日页共用的逐日行整理，规则与 History.vue 原实现相同。
import { FORWARD_START } from './continuous.js'
export const splitOf = d => d.wp?.display?.forward_start || d.wp?.display?.launch_date || FORWARD_START
export function displayRows(d) {
  const x = d.wp?.display
  if (!x) return []
  const main = new Map(x.rows.map(row => [row.date, row])), split = splitOf(d)
  return [...x.backtest_rows.map(row => ({ ...row, source: 'backtest' })),
    ...d.rows.filter(row => row.date >= split).map(r => ({
      ...main.get(r.date), date: r.date, spx_close: r.spx_close, source: 'record', gap: !main.has(r.date),
      status: main.get(r.date)?.status || (r.date === d.latest.date ? 'not_computed' : 'missing') }))]
}
// 图上提示框里一盏灯的文字，历史图与今日小图同一口径：缺主行写"缺失"，有记录但不可判写"不可判"，灭不得写成亮。
export function laneText(row, key, { t, flag, raw, red }) {
  if (row.gap) return `◇ ${t('missing')}`
  const value = key === 'raw' ? row.w_prime : key === 'display' ? red(row) : row.g2
  const glyph = value === 1 ? (key === 'g2' ? '◆' : key === 'display' && row.w_prime === 0 ? '◉' : '●') : value === 0 ? '○' : '◇'
  return `${glyph} ${key === 'raw' ? raw(row) : flag(value)}`
}
// 连续同值合并成一段：{ from, to, kind }
export function runs(list) {
  const out = []
  list.forEach((kind, i) => {
    const last = out.at(-1)
    if (last && last.kind === kind) last.to = i
    else out.push({ from: i, to: i, kind })
  })
  return out.filter(r => r.kind != null)
}
