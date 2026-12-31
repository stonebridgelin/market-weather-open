// 运行时读取生成器发布的数据文件（相对 base，即 /market-weather-web/）。
// 多个文件分别请求，可能取到不同发布版本（部署切换、缓存）；核对同一版本与日期后才使用，否则有界重试（R-W1-I02）。

const base = import.meta.env.BASE_URL
export const CONTRACT = 't03-contract-1'

// 页面所需字段与类型（与生成器 build.py 的 TYPES、schema.json 的 fields[*].type 逐字一致；Gemini T03 R1-B03）。
// schema.json 缺其中任一字段或类型不同，或数据行缺 schema 规定的键 → 明确报不兼容，不渲染、不填默认值。
export const REQUIRED_FIELDS = {
  date: "date", is_backfill: "boolean|null", W: "0|1|null", W3: "0|1|null", S1: "0|1|null", L1: "0|1|null",
  L2: "0|1|null", L3: "0|1|null", L4: "0|1|null", L5: "0|1|null", n_lit: "integer|null",
  n_available: "integer|null", spx_close: "number|null", mr_A: "integer|null", mr_B: "integer|null",
  PU: "0|1|null", PU_B: "0|1|null", mr_status: "string|null", mr_A_status: "string|null",
  mr_B_status: "string|null", obs_spx: "date|null", obs_vix: "date|null", obs_oas: "date|null",
  clock_start: "string|null", clock_freeze: "string|null", SM1_state: "0|1|null", SM2_state: "0|1|null",
  SM3_state: "0|1|null", SM4_state: "0|1|null", SM1_counter: "integer|null", SM2_counter: "integer|null",
  SM3_counter: "integer|null", SM4_counter: "integer|null", SM1_event: "string|null（'' = 无转换）",
  SM2_event: "string|null（'' = 无转换）", SM3_event: "string|null（'' = 无转换）", SM4_event: "string|null（'' = 无转换）",
  SM4_angles: "array of '1'|'0'|'-' (length 5) | null", SM4_n_available: "integer|null",
  SM4_n_good: "integer|null", on_time_local: "boolean|null", chain_line: "integer", payload_hash: "hex64",
  ledger_pending: "boolean",
  receipts: "array of {tsa: string, gen_time: string, conservative_time: string, valid: string, evidence: string, tsr_file: string}",
  links: "object {payload, day_list, tsa, clock}: url",
}

function checkSchema(schema, rows) {
  const f = schema && schema.fields
  if (!f || typeof f !== 'object') return 'schema.json 没有字段定义，与页面不兼容'
  for (const [k, t] of Object.entries(REQUIRED_FIELDS)) {
    if (!f[k] || f[k].type !== t) return `schema.json 字段定义与页面不兼容（${k}）`
  }
  const keys = Object.keys(f)
  for (const r of rows) {
    const miss = keys.find((k) => !(k in r))
    if (miss) return `数据行缺少 schema 规定的字段 ${miss}，与页面不兼容`
  }
  return null
}

// S4：单个请求的上限。响应头与正文共用同一个计时器，不分段重新计时。
export const REQUEST_TIMEOUT_MS = 15000

// read 接收响应并读完正文；超时时中止请求并立即结束等待，即使底层忽略中止信号。
async function request(name, nonce, read) {
  const ctrl = typeof AbortController === 'function' ? new AbortController() : null
  let timer = null
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => {
      ctrl?.abort()
      reject(new Error(`读取 ${name} 超时（${REQUEST_TIMEOUT_MS / 1000} 秒）`))
    }, REQUEST_TIMEOUT_MS)
  })
  try {
    const r = await Promise.race([
      fetch(`${base}data/${name}?v=${nonce}`, { cache: 'no-store', ...(ctrl ? { signal: ctrl.signal } : {}) }),
      timeout,
    ])
    return await Promise.race([read(r), timeout])
  } finally {
    clearTimeout(timer)
  }
}

const get = (name, nonce) => request(name, nonce, async (r) => {
  if (!r.ok) throw new Error(`读取 ${name} 失败（HTTP ${r.status}）`)
  return r.json()
})

export function checkConsistent(latest, history, build, schema) {
  for (const [n, j] of [['latest', latest], ['history', history], ['build', build], ['schema', schema]]) {
    if (j.contract !== CONTRACT) return `${n}.json 的数据契约 ${j.contract} 与页面 ${CONTRACT} 不兼容`
  }
  const ver = build.version
  for (const [n, j] of [['latest', latest], ['history', history], ['schema', schema]]) {
    if (j.version !== ver) return `${n}.json 与 build.json 不是同一发布版本`
  }
  const last = history.rows.length ? history.rows[history.rows.length - 1] : null
  const ld = latest.row ? latest.row.date : null
  if (ld !== (last ? last.date : null) || ld !== build.latest_record_date) return '最新记录日在各文件间不一致'
  if ((latest.row ? latest.row.payload_hash : null) !== build.last_payload_hash) return 'latest.json 与 build.json 的载荷哈希不一致'
  return checkSchema(schema, latest.row ? [latest.row, ...history.rows] : history.rows)
}

// T04 行业页的可选数据（data/sectors.json）。与 T03 主数据分开读取：读不到或不兼容时只影响行业页，不影响其他页。
export async function loadSectors() {
  try {
    return await request('sectors.json', Date.now(), async (r) => {
      if (!r.ok) return { s: null, err: `读取 sectors.json 失败（HTTP ${r.status}）` }
      const s = await r.json()
      if (!s || s.schema !== 'mw-sectors/1' || typeof s.available !== 'boolean') return { s: null, err: '行业数据与页面不兼容' }
      return { s, err: '' }
    })
  } catch (e) {
    return { s: null, err: `读取 sectors.json 失败（${String(e.message || e)}）` }
  }
}

// T05 个股页的可选数据（data/stocks.json）。与 T03 主数据、T04 行业数据分开读取：读不到或不兼容时只影响个股页。
export async function loadStocks() {
  try {
    return await request('stocks.json', Date.now(), async (r) => {
      if (!r.ok) return { s: null, err: `读取 stocks.json 失败（HTTP ${r.status}）` }
      const s = await r.json()
      if (!s || s.schema !== 'mw-stocks/2' || typeof s.available !== 'boolean') return { s: null, err: '个股数据与页面不兼容' }
      return { s, err: '' }
    })
  } catch (e) {
    return { s: null, err: `读取 stocks.json 失败（${String(e.message || e)}）` }
  }
}

// ── 两级预警展示（展示设计 v6 §2 ＋ v9 §B，已签）：build.json 含 wprime_display_sha256（已切换）时一并取
// data/wprime_display.json，核对 version 与 SHA-256（WebCrypto），并按与生成器回读相同的两个分支核对 rows；
// 回测只校验 backtest_end < launch_date、backtest_rows 末行 = backtest_end、rows 首行 ≥ launch_date（Gemini S02）。
// 任一不符、404、结构非法 → 与其他文件同一重试（同一 nonce，最多 3 次），仍失败报"数据版本不一致"，不显示部分数据。
// 补充 B 合并版 §8：/2 以 launch_date 为界，/3 以 forward_start 为界；两分支都保留版本、哈希与 latest.json.wprime 核对。
export const WPD_SCHEMA = 'mw-wprime-display/2'
export const WPD_SCHEMA_3 = 'mw-wprime-display/3'
export const WPD_SCHEMA_4 = 'mw-wprime-display/4'
const B0_KEYS = ['red_display', 'red_off_streak', 'tier_display']
export const WP_LATEST_KEYS = ['a_prime', 'date', 'g2', 'n_prime', 'phase', 'reason', 'reason_text', 'status', 'tier', 'w_prime']
export const WP_NOT_COMPUTED = { status: 'not_computed', phase: null, reason: 'not_computed', reason_text: '尚未计算', w_prime: null, g2: null, a_prime: null, n_prime: null, tier: 'missing' }

async function sha256hex(buf) {
  const d = await globalThis.crypto.subtle.digest('SHA-256', buf)
  return [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, '0')).join('')
}

export async function getDisplay(nonce) {
  return request('wprime_display.json', nonce, async (r) => {
    if (!r.ok) throw new Error(`读取 wprime_display.json 失败（HTTP ${r.status}）`)
    const buf = await r.arrayBuffer()
    return { buf, json: JSON.parse(new TextDecoder('utf-8').decode(buf)) }
  })
}

const sameKeys = (o, keys) => o !== null && typeof o === 'object' && !Array.isArray(o) && Object.keys(o).length === keys.length && keys.every((k) => Object.hasOwn(o, k))

function tradingDate(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false
  const [year, month, day] = value.split('-').map(Number)
  const leap = (year % 4 === 0 && year % 100 !== 0) || year % 400 === 0
  const last = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]
  return year > 0 && day >= 1 && day <= last
}
const publicB0 = row => row && [null, 0, 1].includes(row.red_display) &&
  [0, 1, 2, 3].includes(row.red_off_streak) &&
  (row.red_display === 1 ? row.tier_display === 'red' :
    row.red_display === 0 ? row.tier_display === (row.g2 === 1 ? 'yellow' : row.g2 === 0 ? 'none' : 'missing') :
    row.red_off_streak === 0 && row.tier_display === (row.g2 === 1 ? 'yellow_red_unknown' : 'missing'))

export async function checkDisplay(latest, build, disp, buf) {
  if (!disp || ![WPD_SCHEMA, WPD_SCHEMA_3, WPD_SCHEMA_4].includes(disp.schema) || disp.version !== build.version) return 'wprime_display.json 与 build.json 不是同一发布版本'
  if (await sha256hex(buf) !== build.wprime_display_sha256) return 'wprime_display.json 的 SHA-256 与 build.json 不符'
  if (!Array.isArray(disp.rows) || !Array.isArray(disp.backtest_rows) || !disp.rows.length || !disp.backtest_rows.length) return 'wprime_display.json 结构非法'
  const is4 = disp.schema === WPD_SCHEMA_4
  if (is4 && (!tradingDate(disp.effective_date) || ![...disp.rows, ...disp.backtest_rows].every(publicB0))) return 'wprime_display.json 的 B0 字段非法'
  const keys = is4 ? [...WP_LATEST_KEYS, ...B0_KEYS] : WP_LATEST_KEYS
  const notComputed = is4 ? { ...WP_NOT_COMPUTED, red_display: null, red_off_streak: null, tier_display: 'missing' } : WP_NOT_COMPUTED
  const w = latest.wprime
  if (!sameKeys(w, keys) || !latest.row || w.date !== latest.row.date) return 'latest.json 的 wprime 对象与当日记录不符'
  const same = disp.rows.filter((r) => r.date === w.date)
  if (w.status !== 'not_computed') {
    if (same.length !== 1 || keys.some((k) => w[k] !== same[0][k])) return 'latest.json 的 wprime 与 wprime_display.json 同日期行不一致'
  } else if (same.length || Object.entries(notComputed).some(([k, x]) => w[k] !== x)) return 'latest.json 的 wprime 为"尚未计算"，与 wprime_display.json 不一致'
  const bt = disp.backtest_rows
  const is3 = is4 || disp.schema === WPD_SCHEMA_3
  if (is3) {
    if (typeof disp.forward_start !== 'string' || !/^[0-9a-f]{64}$/.test(disp.display_rebase_sha256 || '') || disp.display_rebase_sha256 !== build.display_rebase_sha256) return 'wprime_display.json 与 build.json 的重设件哈希不符'
    if (disp.rows[0].date !== disp.forward_start) return 'wprime_display.json 的 rows 首行不是 forward_start'
  } else if (Object.hasOwn(disp, 'forward_start') || Object.hasOwn(disp, 'display_rebase_sha256') || Object.hasOwn(build, 'display_rebase_sha256')) return 'mw-wprime-display/2 不得含重设字段'
  const bound = is3 ? disp.forward_start : disp.launch_date
  if (!(disp.backtest_end < bound) || bt[bt.length - 1].date !== disp.backtest_end || !(disp.rows[0].date >= bound)) return 'wprime_display.json 的回测与逐日记录分界不符'
  return null
}

export const TREND_R_SCHEMA = 'mw-trend-r/1'
const TREND_R_DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/
const TREND_R_SOURCES = new Set(['backfill', 'forward'])

export function isRealIsoDate(s) {
  if (typeof s !== 'string') return false
  const m = TREND_R_DATE_RE.exec(s)
  if (!m) return false
  const y = Number(m[1]), mo = Number(m[2]), d = Number(m[3])
  if (y < 1 || mo < 1 || mo > 12 || d < 1 || d > 31) return false
  const dt = new Date(Date.UTC(y, mo - 1, d))
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === mo - 1 && dt.getUTCDate() === d
}

// N05：今日页与说明页共用同一套显示条件（须开启开关且具备有效复盘年月，防止展示不完整试运行标注）
export function shouldShowTrendRPanel(d) {
  if (d?.build?.trend_display !== true) return false
  const tr = d?.trendR
  if (!tr || typeof tr !== 'object') return false
  return isRealIsoDate(tr.review_date)
}

function degradedTrendR(version = null, reviewDate = null) {
  return {
    schema: TREND_R_SCHEMA,
    version: typeof version === 'string' ? version : null,
    degraded: true,
    effective_date: null,
    review_date: isRealIsoDate(reviewDate) ? reviewDate : null,
    rows: [],
  }
}

export function validateTrendR(doc, build) {
  const expectedVer = typeof build?.version === 'string' ? build.version : null
  if (!doc || typeof doc !== 'object' || Array.isArray(doc)) return degradedTrendR(expectedVer)
  if (doc.schema !== TREND_R_SCHEMA || typeof doc.degraded !== 'boolean') return degradedTrendR(expectedVer)
  if (expectedVer && doc.version !== expectedVer) return degradedTrendR(expectedVer)
  if (doc.effective_date !== null && !isRealIsoDate(doc.effective_date)) {
    return degradedTrendR(expectedVer)
  }
  if (doc.review_date !== null && !isRealIsoDate(doc.review_date)) {
    return degradedTrendR(expectedVer)
  }
  if (!Array.isArray(doc.rows)) return degradedTrendR(expectedVer, doc.review_date)
  if (doc.degraded) return degradedTrendR(expectedVer, doc.review_date)
  // N03 & N05：正常非降级文件必须具备真实公历的 effective_date 与 review_date
  if (!isRealIsoDate(doc.effective_date) || !isRealIsoDate(doc.review_date)) {
    return degradedTrendR(expectedVer, doc.review_date)
  }
  const eff = doc.effective_date
  let prevDate = null
  const cleanRows = []
  for (const row of doc.rows) {
    if (!row || typeof row !== 'object' || Array.isArray(row)) return degradedTrendR(expectedVer, doc.review_date)
    const { date, r, source } = row
    if (!isRealIsoDate(date)) return degradedTrendR(expectedVer, doc.review_date)
    if (prevDate !== null && date <= prevDate) return degradedTrendR(expectedVer, doc.review_date)
    if (r !== null && (typeof r !== 'number' || !Number.isInteger(r) || (r !== 0 && r !== 1))) {
      return degradedTrendR(expectedVer, doc.review_date)
    }
    if (typeof source !== 'string' || !TREND_R_SOURCES.has(source)) return degradedTrendR(expectedVer, doc.review_date)
    // N03：生效日前只能是 backfill，生效日当天及之后只能是 forward
    if (date < eff && source !== 'backfill') return degradedTrendR(expectedVer, doc.review_date)
    if (date >= eff && source !== 'forward') return degradedTrendR(expectedVer, doc.review_date)
    prevDate = date
    cleanRows.push({ date, r, source })
  }
  return { ...doc, rows: cleanRows }
}

// 长期趋势 R 试运行数据（V2.2 §4、复审 N03）：前端只看 build.json 的 trend_display 开关决定是否读取，
// 绝不根据 trend_r.json 是否存在来推断开关状态；使用 cache: 'no-cache'（PM 裁定），带独立超时保护，
// 任何错误或结构非法均统一降级，不影响主数据。
export async function loadTrendR(build, nonce = Date.now(), timeoutMs = 4000) {
  if (!build || build.trend_display !== true) return null
  const expectedVer = typeof build.version === 'string' ? build.version : null
  const ctrl = typeof AbortController === 'function' ? new AbortController() : null
  let timer = null
  const timeoutPromise = new Promise((_, reject) => {
    timer = setTimeout(() => {
      ctrl?.abort()
      reject(new Error('trend_r timeout'))
    }, timeoutMs)
  })
  try {
    const r = await Promise.race([
      fetch(`${base}data/trend_r.json?v=${nonce}`, { cache: 'no-cache', ...(ctrl ? { signal: ctrl.signal } : {}) }),
      timeoutPromise,
    ])
    if (!r || !r.ok) return degradedTrendR(expectedVer)
    const doc = await Promise.race([r.json(), timeoutPromise])
    return validateTrendR(doc, build)
  } catch {
    return degradedTrendR(expectedVer)
  } finally {
    if (timer !== null) clearTimeout(timer)
  }
}

// S19 AI 页的可选数据（data/ai.json）。与其他数据分开读取：读不到或不兼容时只影响 AI 页。
export async function loadAi() {
  try {
    return await request('ai.json', Date.now(), async (r) => {
      if (!r.ok) return { s: null, err: `读取 ai.json 失败（HTTP ${r.status}）` }
      const s = await r.json()
      if (!s || s.schema !== 'mw-ai/1' || typeof s.available !== 'boolean' || !Array.isArray(s.days)) return { s: null, err: 'AI 分析数据与页面不兼容' }
      return { s, err: '' }
    })
  } catch (e) {
    return { s: null, err: `读取 ai.json 失败（${String(e.message || e)}）` }
  }
}

const MAIN_FILES = ['latest.json', 'history.json', 'build.json', 'schema.json']

// 审计第一批 M08：checkConsistent 返回的原因是否为契约或 schema 不兼容（停止重试）。按结构判定，不看文字：
// 任一文件契约不同，或该原因正是 checkSchema 对同一数据给出的原因。
function incompatible(why, latest, history, build, schema) {
  if ([latest, history, build, schema].some((j) => j.contract !== CONTRACT)) return true
  return why === checkSchema(schema, latest.row ? [latest.row, ...history.rows] : history.rows)
}

// 审计第一批 M08：每轮重新发起四个主文件的完整请求；四文件读取、checkConsistent、显示文件读取与核对都在同一 try 内，
// 网络与解析异常一律可重试，只有返回的契约或 schema 不兼容原因立即停止；最后一轮失败后不再等待（3 轮最多 2 次等待）。
// loadTrendR 在主数据核对通过之后调用，异常只降级趋势面板，不使主站失败、不触发重试。
export async function loadAll(tries = 3, wait = (ms) => new Promise((r) => setTimeout(r, ms))) {
  let why = ''
  for (let i = 0; i < tries; i++) {
    if (i > 0) await wait(1500)
    const nonce = `${Date.now()}-${i}`
    let ok = null
    let stop = false
    try {
      const [latest, history, build, schema] = await Promise.all(MAIN_FILES.map((n) => get(n, nonce)))
      why = checkConsistent(latest, history, build, schema)
      if (why) {
        stop = incompatible(why, latest, history, build, schema)
      } else if (build.wprime_display_sha256) {
        const { buf, json } = await getDisplay(nonce)
        why = await checkDisplay(latest, build, json, buf)
        if (!why) ok = { latest: latest.row, roles: latest.roles, rows: history.rows, build, wp: { latest: latest.wprime, display: json } }
      } else {
        ok = { latest: latest.row, roles: latest.roles, rows: history.rows, build }
      }
    } catch (e) {
      why = String((e && e.message) || e)
    }
    if (ok) {
      let trendR
      try {
        trendR = await loadTrendR(ok.build, nonce)
      } catch {
        trendR = degradedTrendR(typeof ok.build.version === 'string' ? ok.build.version : null)
      }
      return { ...ok, trendR }
    }
    if (stop) break
  }
  throw new Error(`数据文件不一致，未显示：${why}`)
}

export async function loadSectorHistory() {
  try {
    const data = await get('sectors_history.json', Date.now())
    return data?.schema === 'mw-sectors-history/1' ? data : null
  } catch {
    return null
  }
}
