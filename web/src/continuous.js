// 连续视图只拼接已校验的原记录，不生成日期、不补值。
import { validateReplay } from './replay.js'
export const REPLAY_END = '2026-10-30'
export const FORWARD_START = '2026-11-02'
export const SEGMENTS = {
  replay: { color: '#f1f3f5', label: '历史回算（非前瞻，≤ 2026-10-30）' },
  forward: { color: '#e6f0fa', label: '正式前瞻记录（≥ 2026-11-02）' },
}
export function validDate(s) {
  if (typeof s !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(s)) return false
  const [y, m, d] = s.split('-').map(Number)
  const leap = y % 4 === 0 && (y % 100 !== 0 || y % 400 === 0)
  return y > 0 && m > 0 && m <= 12 && d > 0 && d <= [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
}
export function validateForward(value) {
  if (!Array.isArray(value?.rows)) throw Error('前瞻结构校验失败')
  let previous = ''
  for (const r of value.rows) {
    if (!validDate(r?.date) || r.date <= previous) throw Error('前瞻日期序列校验失败')
    previous = r.date
  }
  return value
}
export function errorCategory(e) {
  const s = String(e?.message || e)
  if (e?.name === 'AbortError') return '超时或取消'
  if (/HTTP|暂不可用/.test(s)) return 'HTTP'
  if (e instanceof SyntaxError) return '解析'
  if (/不合规|校验|不一致|不兼容/.test(s)) return '校验'
  return '网络或加载'
}
export function sourceState(result, source) {
  if (result.status === 'rejected') return { ok: false, reason: errorCategory(result.reason) }
  try {
    const value = source === 'replay' ? validateReplay(result.value) : validateForward(result.value)
    return { ok: true, value, rows: value.rows }
  } catch (e) { return { ok: false, reason: errorCategory(e) } }
}
export function combineSources(replay, forward) {
  const states = { replay, forward }
  const unavailable = { states, rows: [], error: '' }
  if ((replay.ok && replay.rows.some(r => r.date > REPLAY_END)) ||
      (forward.ok && forward.rows.some(r => r.date < FORWARD_START))) return { ...unavailable, error: '数据边界异常' }
  const rows = ['replay', 'forward'].flatMap(source => states[source].ok ? states[source].rows.map(r => ({ ...r, source })) : [])
  if (replay.ok && forward.ok && rows.some((r, i) => i > 0 && r.date <= rows[i - 1].date)) return { ...unavailable, error: '数据边界异常' }
  if (!replay.ok && !forward.ok) return { ...unavailable, error: '两段暂不可用' }
  return { states, rows, error: '' }
}
export function boundaries(rows) {
  const segments = ['replay', 'forward'].flatMap(source => {
    const start = rows.findIndex(r => r.source === source)
    if (start < 0) return []
    return [{ source, start, end: rows.findLastIndex(r => r.source === source), ...SEGMENTS[source] }]
  })
  const replay = segments.find(s => s.source === 'replay')
  return { segments, anchor: rows.length ? (replay ? replay.end : 0) : null,
    anchorDate: replay ? REPLAY_END : FORWARD_START }
}
export function zoomRange(rows, entry = 'history') {
  if (!rows.length) return [0, 0]
  const b = boundaries(rows)
  if (entry === 'boundary') return [Math.max(0, b.anchor - 30), Math.min(rows.length - 1, b.anchor + 30)]
  const replay = b.segments.find(s => s.source === 'replay')
  if (entry === 'replay') return replay ? [replay.start, replay.end] : [0, rows.length - 1]
  return [Math.max(0, rows.length - 126), rows.length - 1]
}
