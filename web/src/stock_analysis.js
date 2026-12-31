// T07 只显示当前发布快照；守卫通过后才调用既有公共工具，不计算新指标。
import { pct1, yesNo } from './sectors.js'
import { tempColor, LEGEND_TEXT, FIXED_NOTE } from './components/sectorsHistory.js'
import { betaText, sectorTempCell } from './stocks.js'

import { snapshotDate } from './snapshotDate.js'

const finite = x => typeof x === 'number' && Number.isFinite(x)
const nonempty = x => typeof x === 'string' && x.trim().length > 0
const validCode = x => typeof x === 'string' && /^[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*$/.test(x)
export const textValue = x => nonempty(x) ? x : '缺失'
export const ratioText = (x, sign = false) => finite(x) && Number.isFinite(x * 100) ? pct1(x, sign) : '缺失'
export const historicalBeta = x => finite(x) ? betaText(x) : '缺失'
export const booleanText = x => typeof x === 'boolean' ? yesNo(x) : '缺失'
export const changeText = x => finite(x) && Number.isInteger(x) ? (x === 0 ? '0' : x > 0 ? `+${x}` : String(x)) : '缺失'
// 附注 B（网页小修卡 A）：个股温度与行业页同一彩色色阶（背景逐档相同）；前景按个股页可读性规则逐档选择，
// 使九档对比度均 ≥ 4.5:1（−4 白字；−3、+4 黑字；其余深灰）。守卫不变：缺失、越界、小数一律无色块。
export { LEGEND_TEXT }
export const STOCK_FIXED_NOTE = FIXED_NOTE.replace('该单元', '该股票')
export const SECTOR_TEMP_REF_NOTE = '行业温度以对应行业 ETF 自身历史为参照；颜色只表示该 ETF 自身历史中的趋势位置。'
const STOCK_TEMP_FG = { '-4': '#ffffff', '-3': '#000000', '4': '#000000' }
export function temperatureCell(x) {
  if (!finite(x) || !Number.isInteger(x) || x < -4 || x > 4) return { text: '缺失', shade: null }
  const v = x === 0 ? 0 : x
  return { text: String(v), shade: { background: tempColor(x).bg, color: STOCK_TEMP_FG[String(v)] || '#1f2933' } }
}
export const sampleNote = n => Number.isInteger(n) && n >= 252 && n < 756
  ? `四项中最少 ${n} 个有效交易日（含当日）` : ''
export function mappingText(row) {
  const sector = textValue(row.gics_sector)
  if (row.sector_etf === null) return `${sector}（本设计无行业 ETF 映射）`
  return `${sector}（${nonempty(row.sector_etf) ? row.sector_etf : '映射信息缺失'}）`
}
export function boundSectorCell(row) {
  if (!nonempty(row.sector_temp_date)) return { text: '缺失', mark: '', shade: null }
  const cell = temperatureCell(row.sector_temp)
  if (!cell.shade) return { text: '缺失', mark: '', shade: null }
  return { ...sectorTempCell(row), shade: cell.shade }
}

// 仅保存代码身份，每次从当前输入重新定位；重复身份视为不可用。
export function currentStock(s, err, code) {
  if (err || s?.available !== true || !Array.isArray(s.stocks) || !validCode(code)) return null
  const matches = s.stocks.filter(r => r && r.ticker === code)
  return matches.length === 1 && matches[0].status === 'ok' ? matches[0] : null
}
export function reconcile(s, err, codes, detail) {
  return { codes: [...new Set(codes)].filter(c => currentStock(s, err, c)).slice(0, 3), detail: currentStock(s, err, detail) ? detail : '' }
}
export function addComparison(s, err, codes, code) {
  const current = reconcile(s, err, codes, '').codes
  if (!currentStock(s, err, code)) return { codes: current, message: '对象暂不可用' }
  if (current.includes(code)) return { codes: current, message: '' }
  if (current.length === 3) return { codes: current, message: '最多对照3个对象' }
  return { codes: [...current, code], message: '' }
}
export const removeComparison = (codes, code) => codes.filter(c => c !== code)
// 已停用：组件改用 snapshotDate.js 的 comparisonDateNote；仅保留供历史测试兼容，不用于页面判断。
export const datesMixed = rows => new Set(rows.map(r => textValue(r.date))).size > 1

export function stockView(row, referenceDate) {
  const metric = (key, label, text, help = '') => ({ key, label, text, help })
  const temp = temperatureCell(row.temp_score)
  return {
    code: row.ticker, name: textValue(row.name), date: snapshotDate(row.date), referenceDate: textValue(referenceDate), mapping: mappingText(row),
    metrics: [
      { key: 'temp_score', label: '温度', ...temp, sampleNote: temp.shade ? sampleNote(row.temp_window_n) : '', help: '基于该股票自身历史分位，不是跨股票绝对冷热或收益预期。' },
      metric('temp_change_5d', '温度较5个交易日前变化（档）', changeText(row.temp_change_5d)),
      metric('above_ma50', '站上50日线', booleanText(row.above_ma50)),
      metric('above_ma200', '站上200日线', booleanText(row.above_ma200)),
      metric('pct_vs_ma50', '距50日线', ratioText(row.pct_vs_ma50, true)),
      metric('pct_vs_ma200', '距200日线', ratioText(row.pct_vs_ma200, true)),
      metric('ret_22d', '近22交易日涨跌', ratioText(row.ret_22d, true), '各自近22个交易日；未核实共同起点'),
      metric('drawdown_252d', '252日回撤', ratioText(row.drawdown_252d)),
      metric('beta_spy', '历史β（SPY）', historicalBeta(row.beta_spy), '过去252个交易日日收益对SPY的回归斜率；历史敏感度，不是预测。'),
      metric('beta_sector', '历史β（行业ETF）', historicalBeta(row.beta_sector), '过去252个交易日日收益对所属行业ETF的回归斜率；ETF见映射行。跨行业参照不同，不作系数排序。'),
      { key: 'sector_temp', label: '行业温度（记录日）', ...boundSectorCell(row), help: '本条已绑定的行业ETF自身历史位置；未重新拼接行业页数据。' },
    ],
  }
}
