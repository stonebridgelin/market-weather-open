// 行业页 13 单元 60 日走势（T04 附注 D v3 第 3–5 节）的纯函数与图表生命周期。只显示 data/sectors_history.json 的已发布值：
// 温度原样、价格涨跌按 §3 末条由已发布 close 换算；不计算任何回测或表现量，不读当前时间。
export const HISTORY_SCHEMA = 'mw-sectors-history/1'
export const HISTORY_UNITS = ['SPY', 'QQQ', 'IWM', 'SMH', 'XLK', 'XLF', 'XLE', 'XLV', 'XLI', 'XLY', 'XLP', 'XLU', 'XLB']
// §4 reason 闭集（与生成器 build.py 的 HISTORY_REASONS 一致，测试核对）
export const HISTORY_REASON_TEXT = {
  missing: '未找到走势数据文件',
  unstable: '走势数据文件在读取期间持续变化',
  timeout: '读取走势数据超过时限',
  read_error: '读取走势数据文件出错',
  empty: '走势数据文件为空',
  json_error: '走势数据文件无法解析',
  schema_mismatch: '走势数据的数据契约不符',
  field_invalid: '走势数据字段不合规',
  units_invalid: '走势数据的单元集合不合规',
  as_of_mismatch: '走势数据与行业数据的截至日不一致',
  latest_sha_mismatch: '走势数据与行业数据不是同一轮生成',
  latest_unavailable: '行业数据不可用',
}
export const TEXT_INCOMPATIBLE = '走势数据与页面不兼容'
export const TEXT_OTHER_VERSION = '走势数据与行业表不是同一版本'
export const TEXT_OTHER_AS_OF = '走势数据与行业表的截至日不一致'
// §2 与 §5 固定文字
export const LEGEND_TEXT = '趋势弱 ↔ 趋势强'
export const FIXED_NOTE = '颜色表示该单元自身历史中的趋势位置，不是风险预测或买卖信号；温度高低与未来涨跌的关系未经检验。'
export const PRICE_NOTE = '灰线：相对 60 日首个有效收盘的价格涨跌，不含分红（与表中"近 22 日涨跌"的总回报口径不同）'

// §5 温度色阶：5 个色点，中间线性渐变
export const TEMP_STOPS = [[-4, '#185783'], [-2, '#a9dfff'], [0, '#f2f3f5'], [2, '#ffc080'], [4, '#bd5900']]
export const PRICE_GRAY = '#8c8c8c'
export const SERIES_TEMP = '温度'
export const SERIES_PRICE = '涨跌'
export const MODES = { temp: '温度', price: '涨跌', both: '两者' }

const rgb = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16))
const hex = (c) => '#' + c.map((x) => Math.round(x).toString(16).padStart(2, '0')).join('')
const lum = (c) => {
  const [r, g, b] = c.map((x) => { const s = x / 255; return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4 })
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

// 温度 → 色块背景与文字色（深色上用白字）；越界按端点；null → 中性浅灰
export function tempColor(score) {
  if (typeof score !== 'number' || !Number.isFinite(score)) return { bg: '#e5e7eb', fg: '#1f2933' }
  const s = Math.max(-4, Math.min(4, score))
  let i = 0
  while (i < TEMP_STOPS.length - 2 && s > TEMP_STOPS[i + 1][0]) i++
  const [x0, c0] = TEMP_STOPS[i], [x1, c1] = TEMP_STOPS[i + 1]
  const t = (s - x0) / (x1 - x0)
  const a = rgb(c0), b = rgb(c1)
  const c = a.map((v, k) => v + (b[k] - v) * t)
  return { bg: hex(c), fg: lum(c) < 0.25 ? '#ffffff' : '#1f2933' }
}

const posFinite = (x) => typeof x === 'number' && Number.isFinite(x) && x > 0

// §3 末条：以窗口内首个正有限 close 为基准；先判空、后计算——当日 close 为 null 或无有效基准时直接返回 null
export function priceChange(rows) {
  const first = rows.find((r) => posFinite(r.close))
  const base = first ? first.close : null
  return rows.map((r) => {
    if (base === null || !posFinite(r.close)) return null
    return (r.close / base - 1) * 100
  })
}

// §5 不足 60 行：标注实际起止日与条数；空序列"无数据"
export function rangeLabel(rows) {
  if (!rows.length) return '无数据'
  return `${rows[0].date} 至 ${rows[rows.length - 1].date}，共 ${rows.length} 条`
}

export const fmtTemp = (x) => (x === null || x === undefined ? '缺失' : String(x))
export const fmtPct = (x) => (x === null || x === undefined ? '缺失' : `${x > 0 ? '+' : ''}${x.toFixed(1)}%`)

// R1 修补（ChatGPT I02）：转换前逐行检查结构，与生成器 build.py 的 _h_row_ok 同一规则——对象、键恰为 date / close / temp、
// date 为合法 YYYY-MM-DD 且 ≤ as_of、close 为正有限数或 null、temp 为 −4…4 整数或 null；同单元日期严格递增、≤ 60 行
const ROW_KEYS = ['close', 'date', 'temp']
const DATE_RX = /^(\d{4})-(\d{2})-(\d{2})$/
export function dateOk(x) {
  const m = typeof x === 'string' && DATE_RX.exec(x)
  if (!m) return false
  const y = Number(m[1]), mo = Number(m[2]), d = Number(m[3])
  const leap = (y % 4 === 0 && y % 100 !== 0) || y % 400 === 0
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][mo - 1]
  return y >= 1 && mo >= 1 && mo <= 12 && d >= 1 && d <= days
}
export function rowOk(r, asOf) {
  if (!r || typeof r !== 'object' || Array.isArray(r)) return false
  const ks = Object.keys(r).sort()
  if (ks.length !== 3 || ks.some((k, i) => k !== ROW_KEYS[i])) return false
  if (!dateOk(r.date) || r.date > asOf) return false
  if (!(r.close === null || posFinite(r.close))) return false
  return r.temp === null || (Number.isInteger(r.temp) && r.temp >= -4 && r.temp <= 4)
}
export function unitRowsOk(rows, asOf) {
  if (!Array.isArray(rows) || rows.length > 60) return false
  for (let i = 0; i < rows.length; i++) {
    if (!rowOk(rows[i], asOf)) return false
    if (i && !(rows[i - 1].date < rows[i].date)) return false
  }
  return true
}

const UNAVAILABLE = (reason) => ({ status: 'unavailable', reason })

// 已读取的发布文件 → 页面视图。expect = 同页 sectors.json 的 { sha: source_sha256, asOf: as_of }；
// R1 修补（ChatGPT I01）：as_of 与 latest_sha256 都一致才显示，任一不符不混用版本。任何结构问题一律"不兼容"，不抛异常
export function historyView(h, expect, err) {
  try {
    if (err) return UNAVAILABLE(err)
    if (!h || typeof h !== 'object' || h.schema !== HISTORY_SCHEMA || typeof h.available !== 'boolean') {
      return UNAVAILABLE(TEXT_INCOMPATIBLE)
    }
    if (!h.available) return UNAVAILABLE(HISTORY_REASON_TEXT[h.reason] || String(h.reason))
    if (!dateOk(h.as_of) || !h.units || typeof h.units !== 'object' || Array.isArray(h.units)
        || !HISTORY_UNITS.every((u) => unitRowsOk(h.units[u], h.as_of))) {
      return UNAVAILABLE(TEXT_INCOMPATIBLE)
    }
    if (expect) {
      if (h.latest_sha256 !== expect.sha) return UNAVAILABLE(TEXT_OTHER_VERSION)
      if (h.as_of !== expect.asOf) return UNAVAILABLE(TEXT_OTHER_AS_OF)
    }
    const units = {}
    for (const u of HISTORY_UNITS) {
      const rows = h.units[u]
      units[u] = { rows, dates: rows.map((r) => r.date), temp: rows.map((r) => r.temp), pct: priceChange(rows), range: rangeLabel(rows) }
    }
    return { status: 'ok', asOf: h.as_of, units }
  } catch (e) {
    return UNAVAILABLE(TEXT_INCOMPATIBLE)
  }
}

// §5 系列身份固定：温度恒为第 0 条、价格恒为第 1 条；模式只改图例选中（可见性），不增删系列
export function modeSelected(mode) {
  return { [SERIES_TEMP]: mode !== 'price', [SERIES_PRICE]: mode !== 'temp' }
}

export function chartOption(u, mode = 'both', small = true) {
  return {
    animation: false,
    grid: small ? { left: 26, right: 40, top: 8, bottom: 8, containLabel: false } : { left: 48, right: 64, top: 28, bottom: 40 },
    legend: { show: false, selected: modeSelected(mode) },
    tooltip: small ? { show: false } : {
      trigger: 'axis',
      formatter: (ps) => {
        const i = ps.length ? ps[0].dataIndex : 0
        return `${u.dates[i]}<br/>温度 ${fmtTemp(u.temp[i])}<br/>涨跌 ${fmtPct(u.pct[i])}`
      },
    },
    xAxis: { type: 'category', data: u.dates, boundaryGap: false,
      axisLabel: small ? { show: false } : { hideOverlap: true }, axisTick: { show: !small } },
    yAxis: [
      { type: 'value', min: -4, max: 4, interval: small ? 4 : 2, name: small ? '' : '温度',
        axisLabel: { fontSize: small ? 9 : 12 } },
      { type: 'value', scale: true, name: small ? '' : '涨跌（%）', splitLine: { show: false },
        axisLabel: { fontSize: small ? 9 : 12, formatter: '{value}%' } },
    ],
    visualMap: { show: false, type: 'continuous', seriesIndex: 0, dimension: 1, min: -4, max: 4,
      inRange: { color: TEMP_STOPS.map((x) => x[1]) } },
    series: [
      { name: SERIES_TEMP, type: 'line', step: 'end', yAxisIndex: 0, data: u.temp, connectNulls: false,
        showSymbol: !small, symbolSize: 4, lineStyle: { width: small ? 1.5 : 2 } },
      { name: SERIES_PRICE, type: 'line', yAxisIndex: 1, data: u.pct, connectNulls: false, showSymbol: false,
        lineStyle: { color: PRICE_GRAY, width: small ? 1 : 1.5 }, itemStyle: { color: PRICE_GRAY } },
    ],
  }
}

// §5 串代与清理：图表实例集中登记；数据刷新或变为不可用时先释放全部实例并关闭展开图；卸载时 disposeAll
export class TrendController {
  constructor(init) {
    this.init = init
    this.charts = new Map()
    this.view = { status: 'loading' }
    this.expanded = null
    this.mode = 'both'
  }

  setPayload(h, expect, err) {
    this.disposeAll()
    this.expanded = null
    this.mode = 'both'
    this.view = historyView(h, expect, err)
    return this.view
  }

  setLoading() {
    this.disposeAll()
    this.expanded = null
    this.view = { status: 'loading' }
  }

  attach(key, el, unit, small = true) {
    this.detach(key)
    if (this.view.status !== 'ok' || !el || !this.view.units[unit]) return null
    const c = this.init(el)
    c.setOption(chartOption(this.view.units[unit], small ? 'both' : this.mode, small), { notMerge: true })
    this.charts.set(key, c)
    return c
  }

  open(unit) {
    if (this.view.status !== 'ok' || !this.view.units[unit]) return false
    this.detach('big')
    this.expanded = unit
    this.mode = 'both'
    return true
  }

  close() {
    this.detach('big')
    this.expanded = null
  }

  setMode(mode) {
    if (!(mode in MODES)) return
    this.mode = mode
    const c = this.charts.get('big')
    if (c) c.setOption({ legend: { selected: modeSelected(mode) } })
  }

  has(key) {
    return this.charts.has(key)
  }

  detach(key) {
    const c = this.charts.get(key)
    if (c) {
      this.charts.delete(key)
      c.dispose()
    }
  }

  disposeAll() {
    for (const k of [...this.charts.keys()]) this.detach(k)
  }

  resize() {
    for (const c of this.charts.values()) c.resize()
  }
}

// 与行业表当前排序一致（Element Plus 表格排序规则：按值比较，相等按原序；降序时整体反转）
export function sortedUnits(units, prop, order) {
  if (!prop || !order) return units.slice()
  const rev = order === 'descending' ? -1 : 1
  return units.map((value, index) => ({ value, index }))
    .sort((a, b) => {
      const x = a.value[prop], y = b.value[prop]
      let o = x < y ? -1 : x > y ? 1 : 0
      if (!o) o = a.index - b.index
      return o * rev
    })
    .map((x) => x.value)
}

// 只请求给定 URL 一次；HTTP / JSON 失败给原因，不回退到其他文件
export async function loadHistory(url, fetcher = fetch) {
  try {
    const r = await fetcher(url, { cache: 'no-store' })
    if (!r.ok) return { h: null, err: `读取 sectors_history.json 失败（HTTP ${r.status}）` }
    return { h: await r.json(), err: '' }
  } catch (e) {
    return { h: null, err: `读取 sectors_history.json 失败（${String((e && e.message) || e)}）` }
  }
}
