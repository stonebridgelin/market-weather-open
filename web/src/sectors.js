// 行业页（T04 设计 v1.6 第 3.3、4.1–4.4 节）的纯显示函数：只选择与格式化 sectors.json 的已发布值，不做任何计算，
// 不读当前时间、不判断数据是否为最近的交易日。生成器 web_build/build.py 的同名常量与此逐字一致（测试核对）。
export const SECTORS_SCHEMA = 'mw-sectors/1'
export const SECTOR_UNITS = ['SPY', 'QQQ', 'IWM', 'SMH', 'XLK', 'XLF', 'XLE', 'XLV', 'XLI', 'XLY', 'XLP', 'XLU', 'XLB']
export const SECTORS9 = ['XLK', 'XLF', 'XLE', 'XLV', 'XLI', 'XLY', 'XLP', 'XLU', 'XLB']
export const REASON_TEXT = {
  missing: '未找到行业数据文件',
  unstable: '行业数据文件在读取期间持续变化',
  timeout: '读取行业数据超过时限',
  read_error: '读取行业数据文件出错',
  empty: '行业数据文件为空',
  json_error: '行业数据文件无法解析',
  schema_mismatch: '行业数据的数据契约不符',
  field_invalid: '行业数据字段不合规',
  units_invalid: '行业数据的单元集合不合规',
  meta_missing: '缺少资格旁注',
  meta_unreadable: '资格旁注无法读取',
  meta_invalid: '资格旁注不合规',
  meta_stale: '资格旁注与当前数据不配套',
  params_unregistered: '模型参数与签发登记不符或未登记',
  version_mismatch: '模型版本与签发版本不符',
  vix_missing_degraded: 'VIX 缺失，模型降级运行',
  model_unknown: '模型名称无法识别',
}
export const reasonText = (r) => REASON_TEXT[r] || String(r)

// 最短往返十进制字符串展开为普通小数（String(number) 可能给出 1e-7、1.5e+21 形式）
function plainDecimal(s) {
  const m = /^(-?)(\d+)(?:\.(\d+))?e([+-]\d+)$/.exec(s)
  if (!m) return s
  const digits = m[2] + (m[3] || '')
  const point = m[2].length + Number(m[4])
  let body
  if (point <= 0) body = '0.' + '0'.repeat(-point) + digits
  else if (point >= digits.length) body = digits + '0'.repeat(point - digits.length)
  else body = digits.slice(0, point) + '.' + digits.slice(point)
  return m[1] + body
}

// 十进制字符串的一位小数半偶舍入（逐位进行，不做任何浮点运算）；-0.0 记为 0.0
function roundHalfEven1(s) {
  const neg = s.startsWith('-')
  const [ip, fp = ''] = (neg ? s.slice(1) : s).split('.')
  const first = (fp + '0')[0]
  const rest = fp.slice(1)
  let n = BigInt(ip + first)                                   // 截断到一位小数后的 10 倍整数
  const zero = /^0*$/.test(rest)
  const half = rest[0] === '5' && /^0*$/.test(rest.slice(1))
  if (!zero && (rest[0] > '5' || (rest[0] === '5' && !half) || (half && n % 2n === 1n))) n += 1n
  const d = n.toString().padStart(2, '0')
  const out = `${d.slice(0, -1)}.${d.slice(-1)}`
  return neg && out !== '0.0' ? `-${out}` : out
}

// 比例 → 一位小数百分数。W3-I01：与生成器 build.py 的 _pct1 为同一算法——v = x*100（float64）；取 v 的最短往返
// 十进制字符串（String(v)，与 Python repr 同一数字串）；对该十进制字符串做一位小数半偶舍入。共用向量：
// web_build/tests/fixtures/pct1_vectors.json
export function pct1(x, sign = false) {
  if (x === null || x === undefined) return '缺失'
  const t = roundHalfEven1(plainDecimal(String(x * 100)))
  return `${sign && !t.startsWith('-') && t !== '0.0' ? '+' : ''}${t}%`
}

// SPY 风力块（3.3）：只有 candidate 才给预报数值；其余状态只给原因与观察值
export function forecastView(s) {
  if (!s || !s.available) return null
  const f = s.forecast
  const base = { status: f.status, date: f.date, now22: pct1(f.vol_now_22d), normal: pct1(f.vol_normal_1y) }
  if (f.status === 'candidate') {
    return { candidate: true, ...base, level: f.level, vol20: pct1(f.vol20_forecast), ratio: f.ratio_vs_normal, model: f.model }
  }
  return { candidate: false, ...base, reason: reasonText(f.reason) }
}

// 汇总条（4.3）：只比较 9 个行业的记录日是否相同，个数原样取 market 的已发布值，不重算
export function summaryBar(s) {
  const m = s.market
  const by = Object.fromEntries(s.units.map((u) => [u.unit, u]))
  const dates = new Set(SECTORS9.map((u) => by[u].date))
  const body = `9 个行业中 ${m.sectors_above_ma200} 个站上 200 日线、${m.sectors_above_ma50} 个站上 50 日线`
  return dates.size === 1 ? `截至 ${[...dates][0]}，${body}` : `${body}（按各行业列示日期，日期不齐）`
}

// 温度色阶（4.1 第 2 条）：只用一种中性灰的深浅表示相对位置（−4 最浅 … +4 最深），不用冷蓝热红
export function tempShade(score) {
  const v = Math.round(238 - (score + 4) * 21)
  return { bg: `rgb(${v}, ${v}, ${v})`, fg: v < 140 ? '#ffffff' : '#1f2933' }
}

export const yesNo = (b) => (b === true ? '是' : b === false ? '否' : '缺失')
