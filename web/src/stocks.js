// 个股页（T05 设计 v1.4 第 5.1、5.2 节）的纯显示函数：只选择与格式化 stocks.json 的已发布值，不做任何计算，
// 不读当前时间、不判断数据是否为最近的交易日。生成器 web_build/build.py 的同名常量与此逐字一致（测试核对）。
export const STOCKS_SCHEMA = 'mw-stocks/2'
export const SECTOR_ORDER = ['信息技术', '金融', '医疗保健', '可选消费', '工业', '必需消费', '能源', '公用事业', '原材料', '通信服务', '房地产']
export const STOCKS_REASON_TEXT = {
  missing: '未找到个股数据文件',
  unstable: '个股数据文件在读取期间持续变化',
  timeout: '读取个股数据超过时限',
  read_error: '读取个股数据文件出错',
  empty: '个股数据文件为空',
  json_error: '个股数据文件无法解析',
  schema_mismatch: '个股数据的数据契约不符',
  field_invalid: '个股数据字段不合规',
  universe_invalid: '股票池与签发登记不符，或个股数据与股票池不一致',
}
export const reasonText = (r) => STOCKS_REASON_TEXT[r] || String(r)

// T05 附注 C §2.2：temp_window_n 校验（只校验该字段）。ok 行须为 0…756 的整数（布尔不算整数），
// 温度非空时 ≥ 252、温度为空时 < 756；其余状态须为 null；缺键即不合规。
export function validStockWindows(stocks) {
  return Array.isArray(stocks) && stocks.every(row => {
    if (!row || typeof row !== 'object' || !Object.hasOwn(row, 'temp_window_n')) return false
    const n = row.temp_window_n
    if (row.status !== 'ok') return n === null
    if (!Number.isInteger(n) || n < 0 || n > 756) return false
    return row.temp_score === null ? n < 756 : n >= 252
  })
}

// 顶部汇总（5.1 第 1 条）：计数原样取 summary 的已发布值，不重算
export function headline(s) {
  const m = s.summary
  let t = `截至 ${s.as_of}，池内 ${m.n_ok} 只中 ${m.n_above_ma200} 只站上 200 日线、${m.n_above_ma50} 只站上 50 日线`
  if (m.n_ok < m.n_total) t += `（共 ${m.n_total} 只，${m.n_total - m.n_ok} 只停更或退市未计）`
  if (m.dates_mixed) t += '；各股记录日不齐（按各行列示）'
  return t
}

// 按 GICS 行业的小表：第 2 节固定顺序，原样取 by_sector
export const sectorRows = (s) => s.summary.by_sector.map((x) => ({
  gics_sector: x.gics_sector, n_total: x.n_total, n_ok: x.n_ok, n_above_ma50: x.n_above_ma50, n_above_ma200: x.n_above_ma200,
}))

const byTicker = (a, b) => (a.ticker < b.ticker ? -1 : a.ticker > b.ticker ? 1 : 0)

// 个股表：只含 status = ok；默认按代码字母序（不按温度或涨跌）
export const okRows = (s) => s.stocks.filter((x) => x.status === 'ok').sort(byTicker)

// 停更 / 退市折叠区：代码、名称、行业、状态；退市另显示退市生效日，停更不显示日期
export const inactiveRows = (s) => s.stocks.filter((x) => x.status !== 'ok').sort(byTicker).map((x) => ({
  ticker: x.ticker, name: x.name, gics_sector: x.gics_sector,
  status: x.status === 'delisted' ? '退市' : '停更', since: x.status === 'delisted' ? x.status_date : null,
}))

// 行业温度单元格：同时显示其记录日；与个股记录日不同时加标注
export function sectorTempCell(row) {
  if (row.sector_temp === null || row.sector_temp === undefined) return { text: '缺失', mark: '' }
  return { text: `${row.sector_temp}（${row.sector_temp_date}）`, mark: row.sector_temp_date !== row.date ? '与个股记录日不同' : '' }
}

// 行业筛选（'' = 全部）与代码搜索（不区分大小写，包含即可）
export function filterRows(rows, sector, query) {
  const q = (query || '').trim().toUpperCase()
  return rows.filter((x) => (!sector || x.gics_sector === sector) && (!q || x.ticker.toUpperCase().includes(q)))
}

// β：3 位小数，不着色
export const betaText = (x) => (x === null || x === undefined ? '缺失' : x.toFixed(3))
