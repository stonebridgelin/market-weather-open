import { dateOk } from './components/sectorsHistory.js'
import { useDisplay } from './i18n.js'

const temperatureOk = n => Number.isInteger(n) && n >= -4 && n <= 4
export function useMarket() {
  const { t, enumText, number, decimal, percent } = useDisplay()
  const cell = (key, label, format, temp = false) => ({ key, label: `market.${label}`, format, temp })
  const field = (key, label, format, temp) => cell(key, label, row => format(row[key]), temp)
  const value = v => typeof v === 'string' && v ? v : t('missing')
  const date = v => dateOk(v) ? v : t('missing')
  const score = v => temperatureOk(v) ? number(v, { signDisplay: 'exceptZero' }) : t('missing')
  const check = v => t(v === true ? 'yes' : v === false ? 'no' : 'missing')
  const beta = value => number(value, { minimumFractionDigits: 3, maximumFractionDigits: 3 })
  const shared = [
    field('date', 'date', date),
    field('temp_change_5d', 'change', decimal),
    field('above_ma50', 'ma50', check), field('above_ma200', 'ma200', check),
    field('pct_vs_ma50', 'vs50', percent), field('pct_vs_ma200', 'vs200', percent),
    field('ret_22d', 'ret', percent), field('drawdown_252d', 'drawdown', percent),
  ]
  return { cell, field, value, date, score, beta, shared, t, enumText, number, decimal, percent }
}

// 仅解码发布协议，未知等级不推断。
export function forecastKey(level) {
  const legacy = ['平静', '正常', '偏高', '风暴']
  const codes = ['calm', 'normal', 'elevated', 'storm']
  const index = Math.max(legacy.indexOf(level), codes.indexOf(level))
  return index < 0 ? 'missing' : `forecast.level${index}`
}
