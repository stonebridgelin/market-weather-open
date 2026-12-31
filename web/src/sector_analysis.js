// T06：只定位当前快照并安全格式化已有观察值，不计算指标或证据等级。
import { SECTOR_UNITS, pct1, yesNo } from './sectors.js'

import { tempColor } from './components/sectorsHistory.js'
import { snapshotDate, comparisonDateNote } from './snapshotDate.js'
export { snapshotDate, comparisonDateNote }

const finiteNumber = (x) => typeof x === 'number' && Number.isFinite(x)
const validTemperature = (x) => finiteNumber(x) && Number.isInteger(x) && x >= -4 && x <= 4
export const textValue = (x) => typeof x === 'string' && x.trim() ? x : '缺失'
export const safePct = (x, sign = false) => finiteNumber(x) && Number.isFinite(x * 100) ? pct1(x, sign) : '缺失'
export const safeYesNo = (x) => typeof x === 'boolean' ? yesNo(x) : '缺失'
export function temperatureCell(x) {
  if (!validTemperature(x)) return { text: '缺失', style: null }
  const shade = tempColor(x)
  return { text: String(x), style: { background: shade.bg, color: shade.fg } }
}
export const changeText = (x) => finiteNumber(x) && Number.isInteger(x) ? (x > 0 ? `+${x}` : String(x === 0 ? 0 : x)) : '缺失'

export function selectableRows(rows, available = true) {
  if (!available || !Array.isArray(rows)) return []
  return rows.filter(r => r && SECTOR_UNITS.includes(r.unit) && (r.status === undefined || r.status === 'ok'))
}
export const resolveDetail = (code, rows, available = true) => selectableRows(rows, available).find(r => r.unit === code) || null
export const reconcileSelection = (codes, rows, available = true) => [...new Set(codes)].filter(code => resolveDetail(code, rows, available)).slice(0, 3)
export const currentRows = (rows, codes, available = true) => reconcileSelection(codes, rows, available).map(code => resolveDetail(code, rows, available))
export function addSelection(codes, code, rows, available = true) {
  const next = reconcileSelection(codes, rows, available)
  if (!resolveDetail(code, rows, available) || next.includes(code)) return { codes: next, message: '' }
  return next.length === 3 ? { codes: next, message: '最多对照3个对象' } : { codes: [...next, code], message: '' }
}
export const removeSelection = (codes, code) => codes.filter(x => x !== code)
// 已停用：组件改用 snapshotDate.js 的 comparisonDateNote；仅保留供历史测试兼容，不用于页面判断。
export const datesDiffer = (rows) => new Set(rows.map(r => textValue(r.date))).size > 1

export const METRICS = [
  { key: 'temp_score', label: '温度', format: x => temperatureCell(x).text },
  { key: 'temp_change_5d', label: '温度较5个交易日前变化（档）', format: changeText },
  { key: 'above_ma50', label: '站上50日线', format: safeYesNo },
  { key: 'above_ma200', label: '站上200日线', format: safeYesNo },
  { key: 'pct_vs_ma50', label: '距50日线', format: x => safePct(x, true) },
  { key: 'pct_vs_ma200', label: '距200日线', format: x => safePct(x, true) },
  { key: 'ret_22d', label: '近22交易日涨跌', format: x => safePct(x, true), note: '各自近22个交易日；未核实共同起点' },
  { key: 'drawdown_252d', label: '252日回撤', format: safePct },
]
export const metricRows = (row) => METRICS.map(m => ({ key: m.key, label: m.label, text: m.format(row[m.key]), note: m.note || '' }))
