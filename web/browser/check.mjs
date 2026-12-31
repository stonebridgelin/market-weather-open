// 扫描整改 S6 V2.4：真实浏览器检查。用 Node 22 自带的 WebSocket 经 DevTools 协议驱动本机 Chrome，
// 发真实鼠标、按键和触摸事件。数据为脚本内合成，外网一律阻断。任一项不符以非 0 退出。
//
//   node web/browser/check.mjs [--dist 目录] [--out 目录] [--chrome 路径] [--only 正则]
import { spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const args = Object.fromEntries(process.argv.slice(2).reduce((out, arg, i, all) =>
  arg.startsWith('--') ? [...out, [arg.slice(2), all[i + 1]]] : out, []))
const dist = path.resolve(args.dist ?? path.join(here, '../dist'))
const out = args.out ? path.resolve(args.out) : null
const only = args.only ? new RegExp(args.only) : null
const CALL_TIMEOUT = 15000

const chromePath = [args.chrome, process.env.CHROME_PATH,
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable', '/usr/bin/chromium', '/usr/bin/chromium-browser',
].find(p => p && fs.existsSync(p))
if (!chromePath) { console.error('找不到 Chrome，检查未执行'); process.exit(2) }

// ── 合成数据 ──
const WEEK = []
for (let day = new Date(Date.UTC(2024, 0, 2)); WEEK.length < 750; day.setUTCDate(day.getUTCDate() + 1)) {
  if (day.getUTCDay() % 6) WEEK.push(day.toISOString().slice(0, 10))
}
const dataSource = fs.readFileSync(path.join(here, '../src/data.js'), 'utf8')
const FIELDS = Object.fromEntries([...dataSource.slice(dataSource.indexOf('REQUIRED_FIELDS = {'), dataSource.indexOf('function checkSchema'))
  .matchAll(/(\w+): "([^"]*)"/g)].map(([, key, type]) => [key, { type }]))

// 一天的灯：返回 [原始 W′, 展示红灯, G2]。末 126 日里安排各种情形。
function lampsOf(i, n) {
  const back = n - 1 - i
  if (back === 100) return [1, 1, 0]
  if (back === 99 || back === 98) return [0, 1, 0]
  if (back >= 70 && back < 76) return [1, 1, 0]
  if (back >= 50 && back < 55) return [0, 0, 0]
  if (back === 40) return [null, null, 0]
  if (back === 30) return [0, 0, 1]
  if (back === 20) return [0, 0, null]
  if (back === 10) return [1, 1, 1]
  return i % 37 === 0 ? [1, 1, 0] : [0, 0, 0]
}

function world({ days = WEEK, split = days.length - 30, effective = null, boundaryGap = false, legacy = false, holes = [] } = {}) {
  const forwardStart = days[split]
  const rows = days.map((date, i) => {
    const [w, red, g2] = lampsOf(i, days.length)
    return { date, status: 'computed', phase: 'forward', reason: null, reason_text: null, w_prime: w, g2,
      red_display: red, red_off_streak: red === 1 && w === 0 ? 2 : 0, n_prime: w === 1 ? 2 : 1, a_prime: w === null ? 3 : 4,
      tier: red === 1 ? 'red' : 'none', tier_display: red === 1 ? 'red' : red === 0 ? (g2 === 1 ? 'yellow' : g2 === 0 ? 'none' : 'missing') : (g2 === 1 ? 'yellow_red_unknown' : 'missing') }
  })
  const close = i => holes.includes(i) ? null : 5000 + i + (i % 5) * 7
  const ledger = days.map((date, i) => {
    const row = Object.fromEntries(Object.keys(FIELDS).map(key => [key, null]))
    return { ...row, date, spx_close: close(i), payload_hash: 'd'.repeat(64), chain_line: i + 1, ledger_pending: false,
      L1: i % 2, L2: i % 3 === 0 ? 1 : 0, L3: i % 7 === 0 ? null : 0, L4: 0, W: lampsOf(i, days.length)[0], n_lit: 1, n_available: 4,
      obs_spx: date, obs_vix: date, obs_oas: date, receipts: [], links: {} }
  })
  // 缺主行：分界日之后去掉一行展示数据；boundaryGap 时去掉分界日的下一记录使分界日本身无主行。
  const gapDay = boundaryGap ? effective : days[days.length - 6]
  const official = rows.slice(split).filter(r => r.date !== gapDay)
  const backtest = rows.slice(0, split).map((r, i) => ({ ...r, spx_close: close(i) }))
  const last = official.at(-1)
  const display = { schema: 'mw-wprime-display/4', version: 'v', forward_start: forwardStart, effective_date: effective ?? forwardStart,
    display_rebase_sha256: 'e'.repeat(64), backtest_end: backtest.at(-1).date, rows: official, backtest_rows: backtest }
  const displayBytes = JSON.stringify(display)
  const wprime = Object.fromEntries(['a_prime', 'date', 'g2', 'n_prime', 'phase', 'reason', 'reason_text', 'status', 'tier', 'w_prime',
    'red_display', 'red_off_streak', 'tier_display'].map(key => [key, last[key]]))
  const common = { version: 'v', contract: 't03-contract-1' }
  const build = { ...common, latest_record_date: days.at(-1), last_payload_hash: 'd'.repeat(64), trend_display: false,
    ...(legacy ? {} : { wprime_display_sha256: createHash('sha256').update(displayBytes).digest('hex'), display_rebase_sha256: 'e'.repeat(64) }) }
  const codes = 'SPY QQQ IWM SMH XLK XLF XLE XLV XLI XLY XLP XLU XLB'.split(' ')
  const hash = 'a'.repeat(64), asOf = days.at(-1)
  return {
    days, split, forwardStart, effective: effective ?? forwardStart, gapDay, rows, close, legacy,
    files: {
      'latest.json': { ...common, row: ledger.at(-1), roles: {}, ...(legacy ? {} : { wprime }) },
      'history.json': { ...common, rows: ledger }, 'build.json': build, 'schema.json': { ...common, fields: FIELDS },
      'wprime_display.json': displayBytes,
      'sectors.json': { schema: 'mw-sectors/1', available: true, as_of: asOf, source_sha256: hash,
        units: codes.map((unit, i) => ({ unit, date: asOf, close: 100 + i, temp_score: (i % 9) - 4, ma50: true, ma200: true, ret_5d: .01, ret_22d: -.02, drawdown_52w: -.1, vol_20d: .2 })),
        forecast: { status: 'candidate', level: '正常', vol20_forecast: .17, ratio_vs_normal: 1.02, model: 'B1+VIX', date: asOf, vol_now_22d: .15, vol_normal_1y: .16 },
        market: { sectors_above_ma50: 6, sectors_above_ma200: 8, sectors_total: 9, vix: 15, vix3m: 17, vix_term: .9, hy_oas: 3.1, ig_oas: 1.1, vix_date: asOf, credit_date: asOf } },
      'sectors_history.json': { schema: 'mw-sectors-history/1', available: true, as_of: asOf, latest_sha256: hash,
        units: Object.fromEntries(codes.map(code => [code, days.slice(-60).map((date, i) => ({ date, close: 100 + i % 9, temp: (i % 9) - 4 }))])) },
      'stocks.json': { schema: 'mw-stocks/2', available: true, as_of: asOf,
        summary: { n_total: 40, n_ok: 39, n_above_ma50: 20, n_above_ma200: 25, dates_mixed: false, by_sector: [] },
        stocks: Array.from({ length: 40 }, (_, i) => ({ ticker: `T${String(i).padStart(2, '0')}`, name: `Sample Company ${i} Incorporated`, gics_sector: i % 2 ? '金融' : '信息技术',
          status: i === 39 ? 'stale' : 'ok', temp_window_n: i === 39 ? null : 500, temp_score: i === 39 ? null : (i % 9) - 4, sector_temp: 1, sector_temp_date: asOf,
          date: asOf, close: 10 + i, ma50: true, ma200: false, ret_5d: .01, ret_22d: .02, drawdown_52w: -.2, vol_20d: .3, beta_spy: 1.1, beta_sector: .9 })) },
    },
  }
}

// ── 服务与浏览器 ──
let current = world()
let failing = new Set(), hanging = false, archiveDelay = 0
const mime = { '.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html', '.json': 'application/json', '.woff2': 'font/woff2' }
const server = http.createServer((request, response) => {
  const name = decodeURIComponent(new URL(request.url, 'http://x').pathname).replace(/^\/market-weather-web\//, '') || 'index.html'
  if (name.startsWith('data/')) {
    const file = name.slice(5), body = current.files[file]
    if (hanging) return
    if (failing.has(file) || body === undefined) { response.writeHead(failing.has(file) ? 500 : 404); return response.end() }
    response.writeHead(200, { 'content-type': 'application/json', 'cache-control': 'no-store' })
    return response.end(typeof body === 'string' ? body : JSON.stringify(body))
  }
  const file = path.join(dist, name)
  if (!file.startsWith(dist) || !fs.existsSync(file)) { response.writeHead(404); return response.end() }
  const reply = () => {
    response.writeHead(200, { 'content-type': mime[path.extname(file)] ?? 'application/octet-stream' })
    response.end(fs.readFileSync(file))
  }
  if (archiveDelay && name.includes('historical_replay')) return setTimeout(reply, archiveDelay)
  reply()
})
await new Promise(ok => server.listen(0, 'localhost', ok))
const origin = `http://localhost:${server.address().port}`, base = `${origin}/market-weather-web/`

const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'mw-browser-'))
const chrome = spawn(chromePath, ['--headless=new', '--remote-debugging-port=0', `--user-data-dir=${profile}`, '--no-first-run',
  '--disable-background-networking', '--disable-component-update', '--disable-sync', '--no-default-browser-check',
  ...(process.platform === 'linux' ? ['--no-sandbox'] : []),
  '--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE localhost', 'about:blank'], { stdio: ['ignore', 'ignore', 'pipe'] })
const wait = new Map(), errors = [], external = []
let ws, session, id = 0, closing = false
let results = []

async function cleanup() {
  closing = true
  try { ws?.close() } catch { /* 连接可能已断开 */ }
  if (chrome.exitCode === null) {
    const gone = new Promise(ok => chrome.once('exit', ok))
    chrome.kill()
    await Promise.race([gone, new Promise(ok => setTimeout(ok, 5000).unref())])
    if (chrome.exitCode === null) chrome.kill('SIGKILL')
  }
  server.closeAllConnections()
  server.close()
  fs.rmSync(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 })
}
let chromeLog = '', lastCall = '', halted = false
function diagnose(message) {
  return { message, step, viewport, lastSuccessfulCall: lastCall, chromeOutput: chromeLog.slice(-4000), results }
}
function fatal(message) {
  if (halted) return
  halted = closing = true
  console.error(message)
  const state = diagnose(message)
  console.error(`现场：步骤 ${state.step || '无'}，宽度 ${state.viewport.width}，最近一次成功调用 ${state.lastSuccessfulCall || '无'}\nChrome 输出末尾：\n${state.chromeOutput.slice(-1500)}`)
  if (out) {
    fs.mkdirSync(out, { recursive: true })
    fs.writeFileSync(path.join(out, 'failure.json'), JSON.stringify(state, null, 1))
  }
  cleanup().finally(() => process.exit(2))
}
chrome.on('exit', code => { if (!closing) fatal(`Chrome 提前退出（${code}）`) })
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => fatal(`收到 ${signal}`))

const address = await new Promise((ok, no) => {
  let buffer = ''
  chrome.stderr.on('data', data => { buffer += data; chromeLog = (chromeLog + data).slice(-8000); const m = buffer.match(/ws:\/\/\S+/); if (m) ok(m[0]) })
  setTimeout(() => no(Error('Chrome 启动超时')), 20000).unref()
}).catch(e => { fatal(e.message); return new Promise(() => {}) })
ws = new WebSocket(address)
await new Promise((ok, no) => { ws.onopen = ok; ws.onerror = () => no(Error('连接 Chrome 失败')) })
function send(method, params = {}) {
  return new Promise((ok, no) => {
    const call = ++id
    // 首次超时即保存现场并以失败结束：页面或标签页已无响应时，继续跑只会掩盖第一个故障，这里不重试。
    const timer = setTimeout(() => { wait.delete(call); fatal(`协议调用超时 ${method}（${step}）`) }, CALL_TIMEOUT)
    wait.set(call, [value => { clearTimeout(timer); lastCall = method; ok(value) }, error => { clearTimeout(timer); no(error) }])
    ws.send(JSON.stringify({ id: call, method, params, sessionId: session }))
  })
}
ws.onmessage = event => {
  const message = JSON.parse(event.data)
  if (message.id) {
    const pending = wait.get(message.id)
    if (!pending) return
    wait.delete(message.id)
    return message.error ? pending[1](Error(JSON.stringify(message.error))) : pending[0](message.result)
  }
  const { method, params } = message
  if (method === 'Inspector.targetCrashed') fatal('页面标签页崩溃')
  else if (method === 'Runtime.exceptionThrown') errors.push(`${params.exceptionDetails.text} ${params.exceptionDetails.exception?.description ?? ''}`)
  else if (method === 'Runtime.consoleAPICalled' && ['error', 'warning'].includes(params.type)) errors.push(params.args.map(a => a.value ?? a.description).join(' '))
  else if (method === 'Fetch.requestPaused') {
    const { url } = params.request
    if (url.startsWith(origin + '/') || url.startsWith('data:')) send('Fetch.continueRequest', { requestId: params.requestId }).catch(() => {})
    else { external.push(url); send('Fetch.failRequest', { requestId: params.requestId, errorReason: 'BlockedByClient' }).catch(() => {}) }
  }
}

// ── 页面操作 ──
const sleep = ms => new Promise(ok => setTimeout(ok, ms))
async function js(expression) {
  const result = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true })
  if (result.exceptionDetails) throw Error(result.exceptionDetails.exception?.description ?? result.exceptionDetails.text)
  return result.result.value
}
const frames = () => js('new Promise(ok => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(ok, 30))))')
async function until(expression, what = expression) {
  for (let i = 0; i < 160; i++) {
    if (await js(expression)) return
    await sleep(50)
  }
  throw Error(`等不到 ${what}`)
}
let viewport = { width: 1280, mobile: false }
async function view(width, mobile = width < 700, height = 900) {
  viewport = { width, mobile }
  await send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile })
  await send('Emulation.setTouchEmulationEnabled', { enabled: mobile })
}
let visit = 0, step = ''
async function go(page = 'history', { language = 'zh', theme = 'light', ready } = {}) {
  step = `${page} ${language} ${theme} ${viewport.width}`
  // 先设偏好再加载，每次换查询串避免同页跳转不重载。
  const blank = `?blank=${++visit}`
  await send('Page.navigate', { url: `${base}${blank}#/about` })
  await until(`location.search===${JSON.stringify(blank)} && document.readyState==='complete'`, '空白页')
  await js(`localStorage.setItem('mw-language',${JSON.stringify(language)});localStorage.setItem('mw-theme',${JSON.stringify(theme)})`)
  const fresh = `?v=${++visit}`
  await send('Page.navigate', { url: `${base}${fresh}#/${page}` })
  await until(`location.search===${JSON.stringify(fresh)} && document.readyState==='complete' && document.documentElement.lang===${JSON.stringify(language)}`, `${page} 新页面`)
  await until(ready ?? ({ history: `!!document.querySelector('.navi canvas, .navi')&&!!document.querySelector('.chart canvas')`,
    today: `!!document.querySelector('.chart canvas')`, sectors: `document.querySelectorAll('.chart canvas').length>=2`,
    stocks: `!!document.querySelector('.market-table tbody tr')`, about: `!!document.querySelector('.reading')`, verify: `!!document.querySelector('.metadata')` })[page], `${page} 页加载`)
  await frames()
}
const box = selector => js(`(()=>{const e=${selector};if(!e)return null;const b=e.getBoundingClientRect();return {x:b.x,y:b.y,w:b.width,h:b.height,cx:b.x+b.width/2,cy:b.y+b.height/2}})()`)
const $ = selector => `document.querySelector(${JSON.stringify(selector)})`
const reveal = selector => js(`${selector}.scrollIntoView({block:'center'})`).then(frames)
const mouse = (type, x, y, buttons = 1, extra = {}) => send('Input.dispatchMouseEvent',
  { type, x, y, button: type === 'mouseMoved' && !buttons ? 'none' : 'left', buttons, clickCount: 1, ...extra })
async function click(selector) {
  await reveal(selector)
  const b = await box(selector)
  await mouse('mousePressed', b.cx, b.cy)
  await mouse('mouseReleased', b.cx, b.cy, 0)
  await frames()
}
async function drag(x, y, x2, y2 = y, steps = 6) {
  await mouse('mousePressed', x, y)
  for (let i = 1; i <= steps; i++) await mouse('mouseMoved', x + (x2 - x) * i / steps, y + (y2 - y) * i / steps)
  await mouse('mouseReleased', x2, y2, 0)
  await frames()
}
const KEYS = { Tab: 9, Enter: 13, Escape: 27, ' ': 32, PageUp: 33, PageDown: 34, End: 35, Home: 36, ArrowLeft: 37, ArrowUp: 38, ArrowRight: 39, ArrowDown: 40 }
async function key(name, modifiers = 0) {
  const params = { key: name, code: name === ' ' ? 'Space' : name, windowsVirtualKeyCode: KEYS[name], modifiers }
  await send('Input.dispatchKeyEvent', { type: 'keyDown', ...params, ...(name === 'Enter' ? { text: '\r' } : name === ' ' ? { text: ' ' } : {}) })
  await send('Input.dispatchKeyEvent', { type: 'keyUp', ...params })
  await frames()
}
const touch = (type, points) => send('Input.dispatchTouchEvent', { type, touchPoints: points })
async function swipe(from, to, steps = 12, end = 'touchEnd') {
  await touch('touchStart', [from])
  for (let i = 1; i <= steps; i++) {
    await touch('touchMove', [{ x: from.x + (to.x - from.x) * i / steps, y: from.y + (to.y - from.y) * i / steps }])
    await sleep(16)
  }
  await touch(end, [])
  await sleep(250)
  await frames()
}

const fields = () => js(`[...document.querySelectorAll('.field.range input')].map(i=>i.value)`)
const typeInto = (index, value) => js(`(()=>{const i=document.querySelectorAll('.field.range input')[${index}];i.value=${JSON.stringify(value)};i.dispatchEvent(new Event('input',{bubbles:true}))})()`).then(frames)
const rangeRead = () => js(`(()=>{const e=${$('.range-read')};return e.textContent.replace(/\\s+/g,' ').trim()})()`)
const THUMBS = `document.querySelectorAll('.navi-handle')`
const thumbValues = () => js(`[...${THUMBS}].map(e=>+e.getAttribute('aria-valuenow'))`)
const firstRow = () => js(`${$('.history-table tbody th')}?.textContent ?? ''`)
const pageLabel = () => js(`${$('.pagination span')}?.textContent ?? ''`)
const preset = key => click($(`.segments [data-range="${key}"]`))
const nextPage = () => click(`document.querySelectorAll('.pagination button')[1]`)

// 画布上写出的文字：记下内容与左右边界，用来读提示框和分界文字。
const HOOK = `(()=>{const draw=CanvasRenderingContext2D.prototype.fillText;window.__text=[];
CanvasRenderingContext2D.prototype.fillText=function(text,x,y,...rest){const m=this.getTransform(),r=devicePixelRatio,w=this.measureText(text).width*m.a/r;
const at=(m.a*x+m.c*y+m.e)/r,left=this.textAlign==='right'||this.textAlign==='end'?at-w:this.textAlign==='center'?at-w/2:at;
window.__text.push({t:String(text),left,right:left+w,y:(m.b*x+m.d*y+m.f)/r,canvas:this.canvas});if(window.__text.length>4000)window.__text.splice(0,2000);
return draw.call(this,text,x,y,...rest)}
window.__dots=[];const arc=CanvasRenderingContext2D.prototype.arc
CanvasRenderingContext2D.prototype.arc=function(x,y,radius,...rest){const m=this.getTransform(),r=devicePixelRatio
window.__dots.push({x:(m.a*x+m.c*y+m.e)/r,y:(m.b*x+m.d*y+m.f)/r,r:radius*Math.hypot(m.a,m.b)/r,fill:String(this.fillStyle).toLowerCase(),canvas:this.canvas});if(window.__dots.length>4000)window.__dots.splice(0,2000)
return arc.call(this,x,y,radius,...rest)}})()`

// 指到图上第 i 个占位，返回提示框各行（从日期行开始）。
async function tooltip(chartSelector, grid, count, index, spxLabel, narrow) {
  const c = await box(chartSelector)
  const plot = c.w - grid.left - grid.right
  const x = c.x + grid.left + (index + .5) / count * plot, y = c.y + grid.top
  await mouse('mouseMoved', 2, 2, 0)
  await frames()
  await js('window.__text=[]')
  await mouse('mouseMoved', x, y, 0)
  await sleep(120)
  await frames()
  const text = (await js('window.__text.map(x=>x.t)'))
  const spx = text.findLastIndex(t => t.startsWith(spxLabel + ' '))
  if (spx > 0) return { lines: text.slice(spx - 1, spx + 4), x }
  const date = text.findLastIndex(t => /^\d{4}-\d\d-\d\d$/.test(t))
  return { lines: date < 0 ? [] : text.slice(date, date + 2), x }
}

async function check(name, fn) {
  if (only && !only.test(name)) return
  const started = Date.now()
  errors.length = 0
  try {
    current = world()
    failing = new Set()
    hanging = false
    archiveDelay = 0
    step = name
    await view(1280, false)
    await fn()
    assert.deepEqual(errors, [], '控制台有错误或警告')
    results.push({ name, ok: true, ms: Date.now() - started })
    console.log('✓', name)
  } catch (e) {
    results.push({ name, ok: false, ms: Date.now() - started, error: String(e.message) })
    console.log('✗', name, '\n  ', String(e.message).split('\n').slice(0, 8).join('\n   '))
  }
}

const LANGS = ['zh', 'en', 'fr', 'ja'], THEMES = ['light', 'dark'], PAGES = ['today', 'history', 'sectors', 'stocks', 'about', 'verify']
const locale = lang => JSON.parse(fs.readFileSync(path.join(here, `../src/locales/${lang}.json`), 'utf8'))
const ZH = locale('zh')

// 期望文字按数据独立推出。
function expected(w, date, zh = ZH) {
  const i = w.days.indexOf(date)
  if (i < 0) return null
  const gap = !w.legacy && date === w.gapDay
  const row = w.rows[i]
  const word = v => v === 1 ? zh.on : v === 0 ? zh.off : zh.unknown
  const glyph = (v, key) => v === 1 ? (key === 'g2' ? '◆' : key === 'display' && row.w_prime === 0 ? '◉' : '●') : v === 0 ? '○' : '◇'
  const lamp = key => gap ? `◇ ${zh.missing}` : `${glyph(key === 'raw' ? row.w_prime : key === 'display' ? row.red_display : row.g2, key)} ${word(key === 'raw' ? row.w_prime : key === 'display' ? row.red_display : row.g2)}`
  return { close: w.close(i).toLocaleString('en-US', { maximumFractionDigits: 2 }), lamp }
}
const LANE_NAMES = { raw: ZH.term.raw, display: ZH.term.display, g2: ZH.term.g2 }

// 逐日核对提示框。chartDays 为横轴占位，一像素多于一日时日期允许相差一像素对应的日数。
async function tooltips(w, chart, grid, chartDays, lanes, indices) {
  const c = await box(chart)
  const perPixel = chartDays.length / (c.w - grid.left - grid.right)
  const slack = perPixel > 1 ? Math.ceil(perPixel) : 0
  let checked = 0
  for (const index of indices) {
    const { lines } = await tooltip(chart, grid, chartDays.length, index, ZH.spx, false)
    const date = lines[0]
    const at = chartDays.indexOf(date)
    assert.ok(at >= 0 && Math.abs(at - index) <= slack, `指向 ${chartDays[index]}，提示框日期 ${date}（每像素 ${perPixel.toFixed(2)} 日）`)
    const want = expected(w, date)
    if (!want) { assert.equal(lines[1], ZH.history.effective, `${date} 只有分界线`); assert.equal(lines.length, 2); checked++; continue }
    assert.ok(lines[1].startsWith(ZH.spx) && lines[1].endsWith(want.close), `${date} 收盘价 ${lines[1]} 应为 ${want.close}`)
    lanes.forEach((key, k) => assert.equal(lines[2 + k]?.replace(/\s+/g, ' '), `${LANE_NAMES[key]} ${want.lamp(key)}`, `${date} ${key}`))
    checked++
  }
  return checked
}
const HISTORY_GRID = { left: 56, right: 18, top: 110 }, NARROW_GRID = { left: 46, right: 10, top: 110 }
const chartDaysOf = (w, from, to) => [...new Set([...w.days.filter(d => d >= from && d <= to),
  ...[w.forwardStart, w.effective].filter(d => d >= from && d <= to)])].sort()

let targetId
async function openTab() {
  session = undefined
  if (targetId) await send('Target.closeTarget', { targetId })
  targetId = (await send('Target.createTarget', { url: 'about:blank' })).targetId
  session = (await send('Target.attachToTarget', { targetId, flatten: true })).sessionId
  await send('Runtime.enable')
  await send('Page.enable')
  await send('Inspector.enable')
  await send('Fetch.enable', { patterns: [{ urlPattern: '*' }] })
  await send('Page.addScriptToEvaluateOnNewDocument', { source: HOOK })
}

try {
  const version = await send('Browser.getVersion')
  await openTab()
  console.log('浏览器', version.product, '·', os.type(), os.release(), '· Node', process.version)

  // ── 提示框逐日 ──
  const SATURDAY = (() => { const d = new Date(`${WEEK.at(-60)}T00:00:00Z`); while (d.getUTCDay() !== 6) d.setUTCDate(d.getUTCDate() + 1); return d.toISOString().slice(0, 10) })()
  await check('历史图提示框逐日：普通、连续底纹、延续、不可判、缺主行、只有分界线的日期', async () => {
    current = world({ effective: SATURDAY })
    await go('history')
    const [from, to] = await fields()
    assert.deepEqual([from, to], [WEEK.at(-126), WEEK.at(-1)])
    const days = chartDaysOf(current, from, to)
    assert.equal(days.length, 127)
    await reveal($('.chart'))
    await tooltips(current, $('.chart'), HISTORY_GRID, days, ['raw', 'display', 'g2'], days.map((_, i) => i))
  })
  await check('历史图提示框逐日：分界日恰有记录但缺主行', async () => {
    current = world({ effective: WEEK.at(-12), boundaryGap: true })
    await go('history')
    const [from, to] = await fields()
    const days = chartDaysOf(current, from, to)
    await reveal($('.chart'))
    await tooltips(current, $('.chart'), HISTORY_GRID, days, ['raw', 'display', 'g2'], [days.indexOf(current.gapDay), days.indexOf(current.gapDay) - 1])
  })
  await check('历史图提示框：密集显示（全部记录）按一像素容差，缩短后逐日', async () => {
    current = world({ effective: SATURDAY })
    await go('history')
    await preset('all')
    const days = chartDaysOf(current, WEEK[0], WEEK.at(-1))
    assert.ok(days.length > 410)
    await until(`!!${$('[data-role="dense-note"]')}`)
    await reveal($('.chart'))
    const special = [-101, -100, -99, -76, -71, -51, -41, -31, -21, -11, -6, -1].map(k => days.indexOf(WEEK.at(k)))
    await tooltips(current, $('.chart'), HISTORY_GRID, days, ['raw', 'display', 'g2'], [...special, days.indexOf(SATURDAY), 5, 100, 400])
  })
  await check('今日小图提示框逐日：日期、收盘价、两盏灯、缺主行', async () => {
    await go('today')
    const days = WEEK.slice(-60)
    await reveal($('.chart'))
    await tooltips(current, $('.chart'), HISTORY_GRID, days, ['display', 'g2'], days.map((_, i) => i))
  })
  await check('375 像素今日小图逐日分开且提示框对应', async () => {
    await view(375)
    await go('today')
    const days = WEEK.slice(-60)
    await reveal($('.chart'))
    await tooltips(current, $('.chart'), NARROW_GRID, days, ['display', 'g2'], [0, 9, 19, 29, 39, 49, 54, 59])
  })

  // ── 区间、拖选、日期 ──
  await check('窄屏换算：750 日、绘图区约 275 像素，横移 2 和 5 像素不生效、6 像素生效', async () => {
    await view(375)
    await go('history')
    await preset('all')
    await reveal($('.chart'))
    const c = await box($('.chart'))
    const plot = c.w - 56
    assert.ok(Math.abs(plot - 275) < 40, `绘图区 ${plot}`)
    const days = chartDaysOf(current, WEEK[0], WEEK.at(-1))
    const x = c.x + 46 + plot * .5, y = c.y + 140
    for (const delta of [2, 5]) {
      await drag(x, y, x + delta)
      assert.deepEqual(await fields(), ['', ''], `${delta} 像素`)
    }
    await drag(x, y, x + 6)
    const [from, to] = await fields()
    // 类目下标按指针位置独立换算：每个占位宽 plot/days.length。
    const index = px => Math.max(0, Math.min(days.length - 1, Math.round((px - c.x - 46) / (plot / days.length) - .5)))
    const near = (got, want) => assert.ok(Math.abs(days.indexOf(got) - want) <= 2, `${got} 应约为 ${days[want]}`)
    near(from, index(x)); near(to, index(x + 6))
    assert.ok(to > from)
  })
  await check('拖到绘图区外：拖选框不越过图的左右边界', async () => {
    await go('history')
    await reveal($('.chart'))
    const c = await box($('.chart'))
    await mouse('mousePressed', c.x + c.w / 2, c.y + 140)
    for (const x of [c.x - 200, c.x + c.w + 200]) {
      await mouse('mouseMoved', x, c.y + 140)
      await frames()
      const b = await box($('.brush'))
      assert.ok(b.x >= c.x + 56 - 1 && b.x + b.w <= c.x + c.w - 18 + 1, JSON.stringify([b, c]))
    }
    await mouse('mouseReleased', c.x + c.w + 200, c.y + 140, 0)
  })
  // 价格图里用价格线颜色画出的圆点。重填日期框触发一次重绘后读取。
  async function priceDots(from, to) {
    await typeInto(0, from); await typeInto(1, to)
    await sleep(150)
    await reveal($('.chart'))
    await js('window.__dots=[]')
    await click($('header .tools .btn.icon')); await sleep(200)
    await click($('header .tools .btn.icon')); await sleep(200)
    await js('window.__dots=[]')
    await click($('header .tools .btn.icon')); await sleep(250)
    return js(`(()=>{const cv=${$('.chart canvas')};const line=getComputedStyle(document.documentElement).getPropertyValue('--line').trim().toLowerCase();
      const seen=window.__dots.filter(d=>d.canvas===cv&&d.r>2.5&&d.r<5&&d.fill===line&&d.y<cv.height/devicePixelRatio*.75);return [...new Set(seen.map(d=>Math.round(d.x)))]})()`)
  }
  await check('价格点：单日区间与前后无价的孤立日期有点，连续日期没有点', async () => {
    const n = WEEK.length
    current = world({ holes: [n - 12, n - 10] })
    await go('history')
    assert.deepEqual(await priceDots(WEEK.at(-25), WEEK.at(-20)), [], '连续日期')
    assert.equal((await priceDots(WEEK.at(-3), WEEK.at(-3))).length, 1, '单日区间')
    const isolated = await priceDots(WEEK.at(-14), WEEK.at(-8))
    assert.equal(isolated.length, 1, `孤立日期 ${isolated}`)
    const c = await box($('.chart')), days = chartDaysOf(current, WEEK.at(-14), WEEK.at(-8))
    const x = 56 + (days.indexOf(WEEK.at(-11)) + .5) / days.length * (c.w - 74)
    assert.ok(Math.abs(isolated[0] - x) < 3, `圆点位置 ${isolated[0]}，应约 ${x}`)
  })
  await check('日历：打开、Esc 关闭焦点回按钮；只选一端关闭时区间不变；选两端后写回并回第 1 页', async () => {
    await go('history')
    await preset('y1')
    await nextPage()
    const before = await fields()
    await click($('.field-icon'))
    await until(`!!${$('.cal-day')}`)
    assert.equal(await js(`document.querySelectorAll('.cal-grid').length`), 2)
    await key('Escape')
    await until(`!${$('.cal-day')}`)
    assert.equal(await js(`document.activeElement===${$('.field-icon')}`), true)
    const DAYS = `document.querySelectorAll('.cal-day:not([data-disabled]):not([data-outside-view])')`
    await click($('.field-icon'))
    await until(`!!${$('.cal-day')}`)
    await click(`${DAYS}[0]`)
    await key('Escape')
    await until(`!${$('.cal-day')}`)
    assert.deepEqual(await fields(), before)
    await typeInto(0, '2025-1x')
    await click($('.field-icon'))
    await until(`!!${$('.cal-day')}`)
    const values = await js(`[...${DAYS}].slice(3,8).map(e=>e.getAttribute('data-value'))`)
    await click(`document.querySelector('.cal-day[data-value="${values[0]}"]:not([data-outside-view])')`)
    await click(`document.querySelector('.cal-day[data-value="${values[4]}"]:not([data-outside-view])')`)
    await until(`!${$('.cal-day')}`)
    assert.deepEqual(await fields(), [values[0], values[4]])
    assert.equal(await js(`!!${$('#date-error')}`), false)
    assert.match(await pageLabel(), /^$|第 1 /)
    const chosen = current.days.filter(d => d >= values[0] && d <= values[4])
    assert.equal(await rangeRead(), `${chosen.length} 个交易日${chosen[0]} – ${chosen.at(-1)}`)
    assert.deepEqual(await js(`[...document.querySelectorAll('.history-table tbody th')].map(e=>e.textContent)`), [...chosen].reverse())
    const chartDays = chartDaysOf(current, values[0], values[4])
    await reveal($('.chart'))
    for (const index of [0, chartDays.length - 1]) {
      const { lines } = await tooltip($('.chart'), HISTORY_GRID, chartDays.length, index, ZH.spx)
      assert.equal(lines[0], chartDays[index], '图表区间端点')
    }
  })
  await check('日历四种语言的月份与星期，边界外日期不可选', async () => {
    const seen = new Set()
    for (const language of LANGS) {
      await go('history', { language })
      await click($('.field-icon'))
      await until(`!!${$('.cal-day')}`)
      seen.add(await js(`[...document.querySelectorAll('.cal-grid th, .cal-title')].map(e=>e.textContent).join('|')`))
      assert.ok(await js(`document.querySelectorAll('.cal-day[data-disabled]').length>0`), '末月应有边界外日期')
      await key('Escape')
    }
    assert.equal(seen.size, 4)
  })

  // ── 滑块 ──
  await check('两端与整体平移的真实按键：含 Home、End，整体平移到头即停、日数不变', async () => {
    await go('history')
    await preset('m1')
    const focus = k => js(`${THUMBS}[${k}].focus()`)
    const pan = () => js(`${$('.navi-window')}.focus()`)
    const is = async (from, to) => assert.deepEqual(await thumbValues(), [from, to])
    await is(729, 749)
    await focus(0); await key('ArrowLeft'); await is(728, 749)
    await key('ArrowRight'); await is(729, 749)
    await focus(1); await key('ArrowLeft'); await is(729, 748)
    await preset('m1'); await focus(0); await key('End'); await is(747, 749)
    await preset('m1'); await focus(1); await key('Home'); await is(729, 731)
    await preset('m1'); await focus(0); await key('Home'); await is(0, 749)
    await preset('m1'); await focus(1); await key('End'); await is(729, 749)
    await pan(); await key('ArrowLeft'); await is(728, 748)
    await key('PageUp'); await is(729, 749)
    await key('PageDown'); await is(708, 728)
    await key('Home'); await is(0, 20)
    await key('ArrowLeft'); await is(0, 20)
    await key('End'); await is(729, 749)
    await key('ArrowRight'); await is(729, 749)
    assert.equal(await js(`${$('.navi-window')}.getAttribute('aria-valuetext')`), `${WEEK[729]} – ${WEEK[749]}`)
  })
  await check('鼠标拖左端、整体拖动、越界拖动与两柄靠近', async () => {
    await go('history')
    await preset('y1')
    await reveal($('.navi'))
    const navi = await box($('.navi'))
    const drag0 = async (selector, dx) => { const b = await box(selector); await drag(b.cx, b.cy, b.cx + dx) }
    let [from, to] = await fields()
    await drag0(`${THUMBS}[0]`, navi.w * .05)
    let now = await fields()
    assert.ok(now[0] > from && now[1] === to, `${now}`)
    const span = async () => { const v = await thumbValues(); return v[1] - v[0] + 1 }
    const days = await span()
    ;[from, to] = await fields()
    await drag0($('.navi-window'), -navi.w * .2)
    now = await fields()
    assert.ok(now[0] < from && now[1] < to, `整体拖动起止都应前移 ${now}`)
    assert.equal(await span(), days)
    await drag0($('.navi-window'), -navi.w * 2)
    assert.deepEqual(await thumbValues(), [0, days - 1])
    await drag0(`${THUMBS}[0]`, navi.w * 2)
    assert.deepEqual(await thumbValues(), [days - 3, days - 1], '左柄越过右柄时右柄不动')
    await preset('m1')
    const [lo] = await thumbValues()
    await drag0(`${THUMBS}[1]`, -navi.w * 2)
    assert.deepEqual(await thumbValues(), [lo, lo + 2], '右柄越过左柄时左柄不动')
  })

  // 中断：按起手位置分四处；核对两个日期框原文、图表区间、日数、手柄、明细首行与页码。
  const snapshot = async () => ({ fields: await fields(), read: await rangeRead(), thumbs: await thumbValues(), row: await firstRow(), page: await pageLabel() })
  async function interrupted(width, start, { invalid }) {
    await view(width, true)
    await go('history')
    await preset('y1')
    if (invalid) await typeInto(0, '2025-1x')
    await nextPage()
    await reveal($('.navi'))
    const navi = await box($('.navi'))
    const thumb = k => box(`${THUMBS}[${k}]`)
    const target = start === 'left' ? await thumb(0) : start === 'right' ? await thumb(1)
      : start === 'window' ? await box($('.navi-grip'))
      // 选区以外的滑轨：左柄左边一段。
      : { cx: navi.x + navi.w * .1, cy: navi.cy }
    const before = await snapshot()
    await js(`window.__cancel=0;window.__moved=[];addEventListener('pointercancel',()=>window.__cancel++,true)`)
    await js(`new MutationObserver(()=>{window.__moved.push([...document.querySelectorAll('.navi-handle')].map(e=>e.getAttribute('aria-valuenow')).join())}).observe(${$('.navi')},{subtree:true,attributes:true})`)
    // 先横移让值变化，再竖滑让浏览器接管并发出中断。
    const x = target.cx, y = target.cy
    await touch('touchStart', [{ x, y }])
    // 近一年在全部记录末尾：右柄和整体只能向左移。
    const step = start === 'right' || start === 'window' ? -14 : 14
    for (let i = 1; i <= 4; i++) { await touch('touchMove', [{ x: x + step * i / 2, y }]); await sleep(30) }
    await touch('touchCancel', [])
    await sleep(250); await frames()
    assert.ok(await js('window.__cancel') > 0, '没有发生 pointercancel')
    assert.ok(await js(`window.__moved.some(v=>v!==${JSON.stringify(before.thumbs.join())})`), '中断前数值没有变过')
    assert.deepEqual(await snapshot(), before)
  }
  for (const [name, start] of [['左手柄', 'left'], ['右手柄', 'right'], ['拖柄', 'window'], ['选区外滑轨', 'track']]) {
    await check(`中断整体恢复（375，起手：${name}，起始框有效）`, () => interrupted(375, start, { invalid: false }))
    await check(`中断整体恢复（375，起手：${name}，起始框无效、明细第 2 页）`, () => interrupted(375, start, { invalid: true }))
  }
  await check('竖滑：在手柄、拖柄、选区外滑轨上竖滑，页面滚动、区间不变', async () => {
    await view(375, true)
    await go('history')
    await preset('y1')
    for (const target of [`${THUMBS}[0]`, `${THUMBS}[1]`, $('.navi-grip'), null]) {
      await reveal($('.navi'))
      const navi = await box($('.navi'))
      const b = target ? await box(target) : { cx: navi.x + navi.w * .1, cy: navi.cy }
      const before = [await fields(), await js('scrollY')]
      await swipe({ x: b.cx, y: b.cy }, { x: b.cx, y: b.cy - 160 })
      assert.ok(Math.abs(await js('scrollY') - before[1]) > 40, `页面未滚动 ${target}`)
      assert.deepEqual(await fields(), before[0], `${target}`)
    }
  })
  // 两根手指：第一指拖动期间，第二指按在手柄、滑轨或拖柄上不得开始新拖动、改区间或覆盖快照。
  const point = (selector) => box(selector).then(b => ({ x: b.cx, y: b.cy }))
  async function twoFingers(first, second, { liftSecond = false } = {}) {
    await view(375, true)
    await go('history')
    await preset('y1')
    await typeInto(0, '2025-1x')
    await nextPage()
    await reveal($('.navi'))
    const before = await snapshot()
    const at = async name => name === 'left' ? point(`${THUMBS}[0]`) : name === 'right' ? point(`${THUMBS}[1]`) : name === 'window' ? point($('.navi-grip'))
      : box($('.navi')).then(navi => ({ x: navi.x + navi.w * .1, y: navi.cy }))
    const a = { ...await at(first), id: 1 }
    const shift = first === 'left' ? 14 : -14
    await touch('touchStart', [a])
    try {
    for (let i = 1; i <= 4; i++) { await touch('touchMove', [{ ...a, x: a.x + shift * i / 2 }]); await sleep(30) }
    // 触摸移动按帧派发，等它生效后再取。
    await sleep(80); await frames()
    const moved = await snapshot()
    assert.notDeepEqual(moved.thumbs, before.thumbs, '第一指拖动未生效')
    const held = { ...a, x: a.x + shift * 2 }
    // 第一指改了区间后错误提示消失、版面上移，第二指的位置须此时再取。
    const b = { ...await at(second), id: 2 }
    await touch('touchMove', [held, b]); await sleep(40)
    for (let i = 1; i <= 4; i++) { await touch('touchMove', [held, { ...b, x: b.x - 12 * i }]); await sleep(30) }
    await frames()
    assert.deepEqual(await snapshot(), moved, '第二指改变了区间')
    if (liftSecond) {
      await touch('touchMove', [held]); await sleep(60)
      await touch('touchMove', [{ ...held, x: held.x + shift * 2 }]); await sleep(60)
      await frames()
      assert.notDeepEqual((await snapshot()).thumbs, moved.thumbs, '第二指抬起后第一指不再能拖')
    }
    await touch('touchCancel', [])
    await sleep(250); await frames()
    assert.deepEqual(await snapshot(), before)
    } finally {
      // 多指手势之后 Chrome 不再向同一标签页派发触摸事件，换一个新标签页。
      await touch('touchCancel', []).catch(() => {})
      await openTab()
    }
  }
  await check('双指中断：先手柄后拖柄', () => twoFingers('left', 'window'))
  await check('双指中断：先拖柄后手柄', () => twoFingers('window', 'left'))
  await check('双指中断：先手柄后滑轨', () => twoFingers('right', 'track'))
  await check('第二指先抬起不影响第一指', () => twoFingers('left', 'window', { liftSecond: true }))

  // N02：手工输入覆盖全部记录时仍可清除。
  for (const entry of ['清除筛选', '全部']) {
    await check(`手工输入首末日后经“${entry}”清空两个日期框，区间与日数不变`, async () => {
      await go('history')
      await typeInto(0, WEEK[0]); await typeInto(1, WEEK.at(-1))
      const read = await rangeRead()
      assert.equal(read, `${WEEK.length} 个交易日${WEEK[0]} – ${WEEK.at(-1)}`)
      const selector = entry === '全部' ? $('.segments [data-range="all"]') : $('.filter-card > .btn.ghost')
      assert.equal(await js(`${selector}.disabled`), false, `${entry} 不可点`)
      await click(selector)
      assert.deepEqual(await fields(), ['', ''])
      assert.equal(await rangeRead(), read)
    })
  }

  // N03：旧格式的回算归档晚到。
  const lateDays = []
  for (let d = new Date(Date.UTC(2026, 10, 2)); lateDays.length < 60; d.setUTCDate(d.getUTCDate() + 1)) {
    if (d.getUTCDay() % 6) lateDays.push(d.toISOString().slice(0, 10))
  }
  const count = () => js(`+${$('.range-read strong')}.textContent.replaceAll(',','')`)
  async function late(act, expect) {
    await view(375, true)
    current = world({ days: lateDays, legacy: true })
    archiveDelay = 2500
    await go('history')
    assert.equal(await count(), 60, '归档应尚未到达')
    await act()
    await until(`document.querySelector('.history-table tbody') && ${$('.navi-handle')}?.getAttribute('aria-valuemax') > 60 || ${THUMBS}.length===2 && +${THUMBS}[0].getAttribute('aria-valuemax')>60`, '归档到达')
    await sleep(200); await frames()
    await expect(+await js(`${THUMBS}[0].getAttribute('aria-valuemax')`) + 1)
  }
  await check('归档晚到：未操作则按 63 日重取', () => late(async () => {}, async total => {
    assert.ok(total > 700)
    assert.equal(await count(), 63)
  }))
  await check('归档晚到：选过 1 个月则不动', () => late(() => preset('m1'), async () => {
    assert.equal(await count(), 21)
  }))
  await check('归档晚到：选 1 个月再选全部仍为全部', () => late(async () => { await preset('m1'); await preset('all') }, async total => {
    assert.equal(await count(), total)
    assert.deepEqual(await fields(), ['', ''])
  }))
  await check('归档晚到：中断后恢复原状的拖动不算操作', () => late(async () => {
    await reveal($('.navi'))
    const b = await box(`${THUMBS}[1]`)
    await touch('touchStart', [{ x: b.cx, y: b.cy }])
    for (let i = 1; i <= 4; i++) { await touch('touchMove', [{ x: b.cx - 20 * i, y: b.cy }]); await sleep(30) }
    await touch('touchCancel', [])
    await sleep(100)
  }, async () => {
    assert.equal(await count(), 63)
  }))

  // R3：第一指异常结束后滑块须放开，恢复按下前状态，原手指不得再改区间。375 像素、近 1 年、明细第 2 页。
  const center = selector => box(selector).then(b => ({ x: b.cx, y: b.cy }))
  async function fingerAt(name) {
    if (name === 'left') return center(`${THUMBS}[0]`)
    if (name === 'right') return center(`${THUMBS}[1]`)
    if (name === 'window') return center($('.navi-grip'))
    const navi = await box($('.navi'))
    return { x: navi.x + navi.w * .1, y: navi.cy }
  }
  async function slideFinger(from, dx, steps = 4) {
    for (let i = 1; i <= steps; i++) { await touch('touchMove', [{ x: from.x + dx * i / steps, y: from.y }]); await sleep(30) }
    await sleep(80); await frames()
    return { x: from.x + dx, y: from.y }
  }
  async function startDrag(handle) {
    await view(375, true)
    await go('history')
    await preset('y1')
    await nextPage()
    await reveal($('.navi'))
    const before = await snapshot()
    await js(`window.__down=null;addEventListener('pointerdown',e=>window.__down??={target:e.target,id:e.pointerId},true)`)
    const at = await fingerAt(handle)
    await touch('touchStart', [at])
    const now = await slideFinger(at, handle === 'left' ? 24 : -24)
    assert.notDeepEqual((await snapshot()).thumbs, before.thumbs, '第一指拖动未生效')
    return { before, now }
  }
  // 中断之后，新手指须能真正改变区间。
  async function freshFinger() {
    await reveal($('.navi'))
    const old = await thumbValues()
    const at = await fingerAt('left')
    await touch('touchStart', [at])
    await slideFinger(at, -24)
    await touch('touchEnd', [])
    await sleep(100); await frames()
    assert.notDeepEqual(await thumbValues(), old, '新手指不能改变区间')
  }
  const swallowUp = () => js(`addEventListener('pointerup',e=>e.stopImmediatePropagation(),{capture:true,once:true})`)
  const release = () => js(`window.__down.target.releasePointerCapture(window.__down.id)`)
  const interruptions = {
    '释放捕获后在滑块外松开': async now => {
      await release()
      await touch('touchMove', [{ x: now.x, y: now.y - 200 }]); await sleep(60)
      await touch('touchEnd', [])
    },
    '丢失一次松开事件': async () => { await swallowUp(); await touch('touchEnd', []) },
    '转为 844 像素并丢失松开事件': async () => {
      await swallowUp()
      await send('Emulation.setDeviceMetricsOverride', { width: 844, height: 900, deviceScaleFactor: 2, mobile: true })
      await sleep(150)
      await touch('touchEnd', [])
    },
  }
  for (const [name, end] of Object.entries(interruptions)) {
    for (const handle of ['window', 'left']) {
      await check(`异常结束：${name}（${handle === 'left' ? '左手柄' : '整体拖柄'}）后恢复原状，新手指可拖`, async () => {
        const { before, now } = await startDrag(handle)
        try {
          await end(now)
          await sleep(250); await frames()
          assert.deepEqual(await snapshot(), before)
          await freshFinger()
        } finally { await openTab() }
      })
    }
  }
  await check('异常结束：松开事件落在组件外后恢复原状，新手指可拖', async () => {
    const { before } = await startDrag('left')
    try {
      await js(`document.body.dispatchEvent(new PointerEvent('pointerup',{bubbles:true,pointerId:window.__down.id,pointerType:'touch'}))`)
      await sleep(150); await frames()
      assert.deepEqual(await snapshot(), before)
      await touch('touchEnd', [])
      await freshFinger()
    } finally { await openTab() }
  })
  for (const [name, handle] of [['左手柄', 'left'], ['右手柄', 'right'], ['整体拖柄', 'window'], ['滑轨', 'track']]) {
    await check(`异常结束：中断后原手指继续移动，区间不变（${name}）`, async () => {
      const { before, now } = await startDrag(handle)
      try {
        // 捕获仍在手上时收到失去捕获的通知，组件库会继续收到这根手指的移动。
        await js(`window.__down.target.dispatchEvent(new PointerEvent('lostpointercapture',{bubbles:true,pointerId:window.__down.id,pointerType:'touch'}))`)
        await sleep(120); await frames()
        assert.deepEqual(await snapshot(), before)
        await slideFinger(now, handle === 'left' ? 40 : -40)
        assert.deepEqual(await snapshot(), before, '原手指仍能改区间')
        await touch('touchEnd', [])
        await sleep(150); await frames()
        assert.deepEqual(await snapshot(), before)
        await freshFinger()
      } finally { await openTab() }
    })
    await check(`正常松开后结果保留（${name}）`, async () => {
      const { before } = await startDrag(handle)
      const moved = await snapshot()
      await touch('touchEnd', [])
      await sleep(300); await frames()
      assert.deepEqual(await snapshot(), moved)
      assert.notDeepEqual(moved.thumbs, before.thumbs)
    })
  }

  // R3：回算归档在拖动期间到达，按中断处理。
  async function arriving(width, handle, { month, finish }) {
    await view(width, width < 700)
    current = world({ days: lateDays, legacy: true })
    archiveDelay = 3000
    await go('history')
    assert.equal(await count(), 60, '归档应尚未到达')
    if (month) await preset('m1')
    const pressed = await fields()
    await reveal($('.navi'))
    const mobile = width < 700
    let at = handle === 'left' ? await center(`${THUMBS}[0]`) : await center($('.navi-grip'))
    const move = async dx => {
      if (mobile) { at = await slideFinger(at, dx); return }
      for (let i = 1; i <= 4; i++) { await mouse('mouseMoved', at.x + dx * i / 4, at.y); await sleep(30) }
      at = { x: at.x + dx, y: at.y }
    }
    if (mobile) await touch('touchStart', [at])
    else await mouse('mousePressed', at.x, at.y)
    try {
      await move(24)
      assert.equal(await js(`+${THUMBS}[0].getAttribute('aria-valuemax')`), 59, '拖动开始前归档已到达')
      await until(`+${THUMBS}[0].getAttribute('aria-valuemax')>60`, '归档到达')
      await sleep(200); await frames()
      if (finish === 'cancel') await touch('touchCancel', [])
      else {
        await move(-60)
        if (mobile) await touch('touchEnd', [])
        else await mouse('mouseReleased', at.x, at.y, 0)
      }
      await sleep(250); await frames()
      if (month) {
        assert.deepEqual(await fields(), pressed)
        assert.equal(await count(), 21)
      } else {
        assert.equal(await count(), mobile ? 63 : 126)
        assert.equal((await fields())[1], lateDays.at(-1), '末日应为最新一日')
      }
    } finally { if (mobile) await openTab() }
  }
  for (const [name, handle] of [['左手柄', 'left'], ['整体拖柄', 'window']]) {
    await check(`拖动中归档到达后取消：按完整数据取最近 63 日（${name}）`, () => arriving(375, handle, { finish: 'cancel' }))
    await check(`拖动中归档到达后继续移动再松开：仍为最近 63 日（${name}）`, () => arriving(375, handle, { finish: 'move' }))
    await check(`选 1 个月后拖动中归档到达再取消：起止日期不变（${name}）`, () => arriving(375, handle, { month: true, finish: 'cancel' }))
  }
  await check('桌面 1280 鼠标拖动中归档到达：按完整数据取最近 126 日', () => arriving(1280, 'left', { finish: 'move' }))

  await check('空区间无选区；1、2、3 日起始状态下手柄按 3 日显示、日期框不变', async () => {
    await go('history')
    for (const [from, to, shown] of [['2030-01-01', '2030-02-01', 0], [WEEK.at(-5), WEEK.at(-5), 3], [WEEK.at(-5), WEEK.at(-4), 3], [WEEK.at(-5), WEEK.at(-3), 3]]) {
      await typeInto(0, from); await typeInto(1, to)
      const values = await thumbValues()
      assert.equal(values.length, shown ? 2 : 0, `${from} ${to}`)
      if (shown) assert.equal(values[1] - values[0] + 1, 3)
      assert.deepEqual(await fields(), [from, to])
    }
  })
  await check('1、2、3 日区间拖动中断后原样恢复', async () => {
    for (const span of [1, 2, 3]) {
      await view(375, true)
      await go('history')
      const from = WEEK.at(-40), to = WEEK.at(-40 + span - 1)
      await typeInto(0, from); await typeInto(1, to)
      await reveal($('.navi'))
      const before = await snapshot()
      const b = await box(`${THUMBS}[0]`)
      await touch('touchStart', [{ x: b.cx, y: b.cy }])
      for (let i = 1; i <= 4; i++) { await touch('touchMove', [{ x: b.cx - 20 * i, y: b.cy }]); await sleep(30) }
      assert.notDeepEqual(await thumbValues(), before.thumbs, '中断前数值没有变过')
      await touch('touchCancel', [])
      await sleep(250)
      assert.deepEqual(await snapshot(), before)
    }
  })
  await check('触摸平移：375 像素 63、21、3 日拖柄可平移、日数不变；命中区 44×44 且不重叠手柄', async () => {
    await view(375, true)
    await go('history')
    for (const [span, set] of [[63, () => preset('m3')], [21, () => preset('m1')], [3, async () => { await typeInto(0, WEEK.at(-30)); await typeInto(1, WEEK.at(-28)) }]]) {
      await set()
      await reveal($('.navi'))
      const grip = await box($('.navi-grip'))
      assert.ok(grip.w >= 44 && grip.h >= 44, JSON.stringify(grip))
      for (const [px, py] of [[.5, .5], [.02, .02], [.98, .02], [.02, .98], [.98, .98]]) {
        assert.equal(await js(`document.elementFromPoint(${grip.x + grip.w * px},${grip.y + grip.h * py})===${$('.navi-grip')}`), true, `命中点 ${px},${py}`)
      }
      const before = await thumbValues(), dates = await fields()
      await swipe({ x: grip.cx, y: grip.cy }, { x: grip.cx - 90, y: grip.cy }, 9)
      const after = await thumbValues(), moved = await fields()
      assert.equal(after[1] - after[0] + 1, span)
      assert.ok(moved[0] < dates[0] && moved[1] < dates[1] && after[0] < before[0], `${dates} -> ${moved}`)
    }
    assert.equal(await js('document.documentElement.scrollWidth<=innerWidth'), true)
    for (const selector of ['.navi-grip', '.navi-handle', '.slider']) assert.equal(await js(`getComputedStyle(${$(selector)}).touchAction`), 'pan-y', selector)
  })
  await check('844 触屏显示拖柄；1280 鼠标不显示，中间一块可拖', async () => {
    await view(844, true)
    await go('history')
    assert.equal(await js(`!!${$('.navi-grip')}`), true)
    await view(1280, false)
    await go('history')
    assert.equal(await js(`!!${$('.navi-grip')}`), false)
    assert.equal(await js(`getComputedStyle(${$('.navi-window')}).touchAction`), 'pan-y')
    assert.equal(await js(`getComputedStyle(${$('.navi-window')}).pointerEvents`), 'auto')
  })

  // ── 分界文字 ──
  for (const language of LANGS) {
    await check(`分界文字在画布内且在绘图区上方，375 与 280 像素（${language}）：靠左、居中、靠右`, async () => {
      const pack = locale(language)
      // 375 像素下各语言名称都放得下一行；280 像素用来走换行路径。
      let wrapped = 0
      for (const width of [375, 280]) {
      // 居中与靠左靠右靠分界日在区间里的位置决定。
      for (const [effective, split] of [['2026-12-07', 'left'], ['2026-12-21', 'right'], ['2026-12-07', 'middle']]) {
        const days = []
        for (let d = new Date(Date.UTC(2026, 0, 1)); days.length < 320; d.setUTCDate(d.getUTCDate() + 1)) {
          if (d.getUTCDay() % 6) days.push(d.toISOString().slice(0, 10))
        }
        const end = days.indexOf('2026-12-21') + 1
        current = world({ days: days.slice(0, end), split: days.indexOf('2026-12-07'), effective })
        await view(width, true)
        await go('history', { language })
        const at = current.days.indexOf(effective)
        const [from, to] = split === 'left' ? [current.days[days.indexOf('2026-12-07')], current.days.at(-1)]
          : split === 'right' ? [current.days.at(-60), current.days.at(-1)] : [current.days[Math.max(0, at - 5)], current.days[Math.min(current.days.length - 1, at + 5)]]
        await js('window.__text=[]')
        await typeInto(0, from); await typeInto(1, to)
        await sleep(150); await frames()
        const seen = await js(`(()=>{const cv=${$('.chart canvas')};return window.__text.filter(x=>x.canvas===cv).map(x=>({t:x.t,left:x.left,right:x.right,y:x.y}))})()`)
        // 绘图区上边取本图实际值：拖出拖选框读它的位置，再拖回原处松开（不足 5 像素不选区间）。
        await reveal($('.chart'))
        const c = await box($('.chart'))
        await mouse('mousePressed', c.x + c.w / 2, c.y + c.h / 2)
        await mouse('mouseMoved', c.x + c.w / 2 + 40, c.y + c.h / 2)
        await frames()
        const top = (await box($('.brush'))).y - c.y
        await mouse('mouseMoved', c.x + c.w / 2, c.y + c.h / 2)
        await mouse('mouseReleased', c.x + c.w / 2, c.y + c.h / 2, 0)
        const visible = [['recordStart', '2026-12-07'], ['effective', effective]].filter(([, day]) => day >= from && day <= to)
        assert.ok(visible.length, `${split} 区间内没有分界`)
        for (const [key, day] of visible) {
          const name = pack.history[key]
          const label = seen.filter(x => x.t === day).map(date => {
            const lines = [date]
            for (let k = 1; k < 6; k++) {
              const line = seen.find(x => Math.abs(x.y - (date.y - 15 * k)) < 2 && x.t !== day && name.includes(x.t.trim()) && x.t.trim().length > 0 && x.left < date.right + 60 && x.right > date.left - 60)
              if (!line) break
              lines.unshift(line)
            }
            return lines
          }).find(lines => lines.slice(0, -1).map(x => x.t.trim()).join('').replace(/\s/g, '') === name.replace(/\s/g, ''))
          if (label && label.length > 2) wrapped++
          assert.ok(label, `${width} ${split} ${key} 名称与日期未全部画出：${JSON.stringify(seen.filter(x => x.y < 130).map(x => x.t))}`)
          for (const item of label) {
            assert.ok(item.left >= -0.5 && item.right <= c.w + 0.5, `${split} ${item.t} 越界 ${item.left.toFixed(1)}…${item.right.toFixed(1)} / ${c.w}`)
            assert.ok(item.y + 6 <= top, `${split} ${item.t} 压进绘图区 y=${item.y.toFixed(1)}，上边 ${top}`)
          }
        }
      }
      }
      if (language === 'fr') assert.ok(wrapped > 0, '没有走到换行路径')
    })
  }

  // ── 键盘与读屏 ──
  async function keyboardFlow(language, theme) {
    await go('today', { language, theme })
    const tabTo = async selector => {
      for (let i = 0; i < 80; i++) {
        if (await js(`document.activeElement?.matches(${JSON.stringify(selector)})`)) {
          assert.equal(await js(`document.activeElement.matches(':focus-visible')`), true, `焦点不可见 ${selector}`)
          return
        }
        await key('Tab')
      }
      throw Error(`Tab 到不了 ${selector}`)
    }
    await tabTo('.nav a[href="#/history"]'); await key('Enter')
    await until(`!!${$('.history-table')}`)
    await tabTo('header [role=combobox]'); await key('Enter'); await until(`!!${$('[role=option]')}`)
    const last = await js(`(()=>{const o=[...document.querySelectorAll('[role=option]')];return o.findIndex(e=>e.getAttribute('aria-selected')==='true')===o.length-1})()`)
    await key(last ? 'ArrowUp' : 'ArrowDown'); await key('Enter')
    await until(`document.documentElement.lang!==${JSON.stringify(language)}`, '换语言')
    assert.equal(await js(`document.activeElement.matches('header [role=combobox]')`), true, '下拉关闭后焦点回按钮')
    const themeBefore = await js(`document.documentElement.dataset.theme`)
    await key('Tab'); await key('Enter')
    assert.notEqual(await js(`document.documentElement.dataset.theme`), themeBefore)
    await tabTo('.segments button'); await key('Enter')
    // 日历是补充入口：去掉它时其余键盘步骤照常核对，日历自身另有用例。
    if (await js(`!!${$('.field-icon')}`)) {
      await tabTo('.field-icon'); await key('Enter'); await until(`!!${$('.cal-day')}`)
      await key('Escape'); await until(`!${$('.cal-day')}`)
      assert.equal(await js(`document.activeElement.matches('.field-icon')`), true)
      const before = await fields()
      await key('Enter'); await until(`!!${$('.cal-day')}`)
      const focused = () => js(`document.activeElement.outerHTML.slice(0,160)`)
      await tabTo('.cal-day')
      await key('ArrowLeft'); await key('ArrowLeft'); await key('ArrowLeft'); await key('ArrowLeft'); await key('Enter')
      await key('ArrowRight'); await key('ArrowRight'); await key('Enter')
      await until(`!${$('.cal-day')}`)
      assert.notDeepEqual(await fields(), before, '键盘选日期未生效')
    }
    await tabTo('.navi-window, .navi-handle')
    const values = await thumbValues()
    await key('ArrowLeft')
    assert.notDeepEqual(await thumbValues(), values)
    await js(`location.hash='#/stocks'`); await until(`!!${$('.market-table tbody tr')}`)
    await tabTo('.field.search input')
    await send('Input.insertText', { text: 'T01' }); await frames()
    assert.equal(await js(`document.querySelectorAll('.market-table tbody tr').length`), 1)
    await tabTo('.market-table .text-button'); await key('Enter'); await until(`!!${$('.inset-head')}`)
    await key('Escape'); await until(`!${$('.inset-head')}`)
    assert.equal(await js(`document.activeElement.matches('.market-table .text-button')`), true)
  }
  for (const theme of THEMES) {
    for (const language of LANGS) {
      await check(`只用键盘：切页、换语言、换主题、选区间、开关日历选日期、移滑块、筛个股、开合详情（${language} / ${theme}）`, () => keyboardFlow(language, theme))
    }
  }
  await check('控件有名称、角色与状态；日期错误与输入框关联', async () => {
    await go('history')
    await typeInto(0, 'abc')
    const bad = await js(`(()=>{const i=${$('.field.range input')};return [i.getAttribute('aria-invalid'),i.getAttribute('aria-describedby'),!!document.getElementById('date-error')]})()`)
    assert.deepEqual(bad, ['true', 'date-error', true])
    const unnamed = await js(`[...document.querySelectorAll('button,a[href],input,[role=slider],[role=switch],[role=combobox]')].filter(e=>e.offsetParent&&!(e.getAttribute('aria-label')||e.textContent.trim()||e.labels?.[0]?.textContent.trim()||e.getAttribute('title'))).map(e=>e.outerHTML.slice(0,80))`)
    assert.deepEqual(unnamed, [])
    assert.match(await js(`${$('header [role=combobox]')}.getAttribute('aria-label')`), /: 中文$/)
    assert.equal(await js(`${$('[role=switch]')}.getAttribute('aria-checked')`), 'false')
  })

  // ── 触控尺寸与版面 ──
  async function touchSizes(language, theme) {
    await view(375, true)
    await go('history', { language, theme })
    const heights = selector => js(`[...document.querySelectorAll(${JSON.stringify(selector)})].map(e=>e.getBoundingClientRect().height)`)
    for (const selector of ['.nav a', 'header [role=combobox]', '.tools .btn.icon', '.segments button', '.field.range input', '.pagination button', ...(await js(`!!${$('.field-icon')}`) ? ['.field-icon'] : [])]) {
      const list = await heights(selector)
      assert.ok(list.length && list.every(h => h >= 43.9), `${selector} ${list}`)
    }
    assert.ok(await js(`[...document.querySelectorAll('.field.range input')].every(i=>parseFloat(getComputedStyle(i).fontSize)>=16)`))
    await click($('header [role=combobox]')); await until(`!!${$('[role=option]')}`)
    assert.ok((await heights('[role=option]')).every(h => h >= 43.9))
    await key('Escape')
    if (!await js(`!!${$('.field-icon')}`)) return
    await click($('.field-icon')); await until(`!!${$('.cal-day')}`)
    assert.ok((await heights('.cal-day:not([data-outside-view])')).every(h => h >= 41.9))
    assert.equal(await js(`document.querySelectorAll('.cal-grid').length`), 1)
  }
  // 详情与排序按钮自身的高度：桌面不低于 36，窄屏不低于 44；相邻按钮命中区不重叠。
  async function tableButtons(language, theme, width) {
    await view(width, width < 700)
    for (const page of ['sectors', 'stocks']) {
      await go(page, { language, theme })
      const list = await js(`[...document.querySelectorAll('.market-table .sort, .market-table .text-button')].map(e=>{const b=e.getBoundingClientRect();return {c:e.className,x:b.x,y:b.y,w:b.width,h:b.height}})`)
      assert.ok(list.some(x => x.c === 'sort') && list.some(x => x.c === 'text-button'), `${page} 缺按钮`)
      const floor = width < 760 ? 44 : 36
      for (const item of list) assert.ok(item.h >= floor - .1, `${page} ${width} .${item.c} 高 ${item.h.toFixed(2)}，应不低于 ${floor}`)
      list.forEach((a, i) => list.slice(i + 1).forEach(b => assert.ok(
        a.x + a.w <= b.x + .5 || b.x + b.w <= a.x + .5 || a.y + a.h <= b.y + .5 || b.y + b.h <= a.y + .5, `${page} ${width} 命中区重叠`)))
    }
  }
  for (const theme of THEMES) {
    for (const language of LANGS) {
      await check(`375 像素可点高度不低于 44（日历日期格 42），输入框字号不低于 16（${language} / ${theme}）`, () => touchSizes(language, theme))
      await check(`行业、个股排序与详情按钮高度且不重叠，375 与 1280（${language} / ${theme}）`, async () => {
        for (const width of [375, 1280]) await tableButtons(language, theme, width)
      })
    }
  }

  for (const theme of THEMES) {
    for (const language of LANGS) {
      await check(`六个页面无横向溢出、无控制台错误：${language} / ${theme}，375、768、1280`, async () => {
        for (const width of [375, 768, 1280]) {
          await view(width, width < 700)
          for (const page of PAGES) {
            await go(page, { language, theme })
            const over = await js('document.documentElement.scrollWidth-innerWidth')
            assert.ok(over <= 0, `${page} ${width} 溢出 ${over}`)
            assert.equal(await js('document.documentElement.dataset.theme'), theme)
          }
        }
      })
    }
  }
  await check('加载、出错、部分失败、旧格式', async () => {
    await view(375, true)
    hanging = true
    await send('Page.navigate', { url: `${base}?v=${++visit}#/today` })
    await until(`!!${$('.skeleton')}`)
    assert.equal(await js('document.documentElement.scrollWidth<=innerWidth'), true)
    hanging = false
    failing = new Set(['latest.json'])
    await send('Page.navigate', { url: `${base}?v=${++visit}#/today` })
    await until(`!!${$('.state .btn.primary')}`)
    assert.equal(await js('document.documentElement.scrollWidth<=innerWidth'), true)
    failing = new Set(['sectors_history.json'])
    await go('sectors', { ready: `!!${$('.state.slim')}` })
    assert.equal(await js('document.documentElement.scrollWidth<=innerWidth'), true)
    failing = new Set()
    // 前两段有意返回 500，控制台报错属预期；此后的报错照常计入。
    errors.length = 0
    // 旧格式的正式记录从 2026-11-02 起，之前由回算归档补齐。
    const later = []
    for (let d = new Date(Date.UTC(2026, 10, 2)); later.length < 60; d.setUTCDate(d.getUTCDate() + 1)) {
      if (d.getUTCDay() % 6) later.push(d.toISOString().slice(0, 10))
    }
    current = world({ days: later, legacy: true })
    await go('today')
    assert.equal(await js(`${$('.dial-name')}.textContent`), 'W')
    await go('history')
    await until(`${$('.range-read strong')}.textContent==='63'`, '旧格式归档并入')
    assert.equal(await js('document.documentElement.scrollWidth<=innerWidth'), true)
  })
  await check('今日页 L1、L2、L3、G2 小条逐日比对', async () => {
    await go('today')
    const n = WEEK.length
    const word = v => v === 1 ? ZH.on : v === 0 ? ZH.off : ZH.unknown
    // 与合成数据的生成规则一致，单独写出。
    const want = {
      L1: i => i % 2, L2: i => i % 3 === 0 ? 1 : 0, L3: i => i % 7 === 0 ? null : 0,
      G2: i => WEEK[i] === current.gapDay ? null : lampsOf(i, n)[2],
    }
    for (const [lamp, value] of Object.entries(want)) {
      const trail = `document.querySelector('[data-lamp="${lamp}"] .trail')`
      await reveal(trail)
      const b = await box(trail)
      assert.equal(await js(`${trail}.children.length`), 30, lamp)
      for (let k = 0; k < 30; k++) {
        const i = n - 30 + k
        await mouse('mouseMoved', b.x + (k + .5) / 30 * b.w, b.cy, 0)
        await frames()
        assert.equal(await js(`document.querySelector('[data-lamp="${lamp}"] .trail-ends').textContent.trim()`), `${WEEK[i]} · ${word(value(i))}`, `${lamp} 第 ${k + 1} 格`)
      }
    }
  })
  await check('今日小图回测说明：窗口内含回测日期才显示；旧格式小图只有一条', async () => {
    const note = () => js(`[...document.querySelectorAll('.footnote')].some(e=>e.textContent===${JSON.stringify(ZH.history.recordNote)})`)
    await go('today')
    assert.equal(await note(), true, '默认分界在近 60 日内')
    current = world({ split: WEEK.length - 80 })
    await go('today')
    assert.equal(await note(), false, '近 60 日全为正式记录')
    const later = []
    for (let d = new Date(Date.UTC(2026, 10, 2)); later.length < 60; d.setUTCDate(d.getUTCDate() + 1)) {
      if (d.getUTCDay() % 6) later.push(d.toISOString().slice(0, 10))
    }
    current = world({ days: later, legacy: true })
    await go('today')
    assert.equal(await note(), false, '旧格式')
    await reveal($('.chart'))
    const { lines } = await tooltip($('.chart'), HISTORY_GRID, 60, 30, ZH.spx)
    const value = current.files['latest.json'] && current.files['history.json'].rows.find(r => r.date === lines[0])?.W
    const lamp = value === 1 ? `● ${ZH.on}` : value === 0 ? `○ ${ZH.off}` : `◇ ${ZH.unknown}`
    assert.deepEqual(lines.slice(2).map(line => line.replace(/\s+/g, ' ')), [`${ZH.today.old} ${lamp}`], '灯态行须恰好一条')
    // 画布上的灯带：沿一日的正中向下找成片着色的竖段，价格区以下只应有一段。
    await mouse('mouseMoved', 2, 2, 0)
    await sleep(150); await frames()
    const c = await box($('.chart'))
    const x = HISTORY_GRID.left + 30.5 / 60 * (c.w - HISTORY_GRID.left - HISTORY_GRID.right)
    const strips = await js(`(()=>{const cv=${$('.chart canvas')},r=cv.width/cv.getBoundingClientRect().width;
      const data=cv.getContext('2d').getImageData(Math.round(${x}*r),0,1,cv.height).data;const runs=[];let from=null;
      for(let y=0;y<=cv.height;y++){const on=y<cv.height&&data[y*4+3]>40;if(on&&from===null)from=y;if(!on&&from!==null){runs.push([from/r,(y-from)/r]);from=null}}
      return runs})()`)
    const price = 14 + 170
    const below = strips.filter(([y, h]) => y > price + 20 && h > 4)
    assert.equal(below.length, 1, `灯带数量 ${JSON.stringify(strips)}`)
    const names = await js(`[...new Set(window.__text.filter(x=>x.t===${JSON.stringify(ZH.today.old)}).map(x=>Math.round(x.y)))]`)
    assert.ok(names.length <= 1, `灯带名称出现在 ${names}`)
  })
  await check('手机点小条到某日后松手保留，点别处恢复', async () => {
    await view(375, true)
    await go('today')
    await reveal($('.trail'))
    const trail = await box($('.trail'))
    const read = () => js(`${$('.lamps .trail-ends')}.textContent`)
    const before = await read()
    const x = trail.x + trail.w * .5, y = trail.cy
    await touch('touchStart', [{ x, y }]); await touch('touchEnd', []); await sleep(300)
    assert.match(await read(), /^\d{4}-\d\d-\d\d · /)
    await reveal($('h1'))
    const head = await box($('h1'))
    await touch('touchStart', [{ x: head.cx, y: head.cy }]); await touch('touchEnd', []); await sleep(300)
    assert.equal(await read(), before)
  })
  for (const theme of THEMES) {
    for (const language of LANGS) {
      await check(`拖选、键盘移滑块、中断恢复、日历：${language} / ${theme}`, async () => {
        await view(1280, false)
        await go('history', { language, theme })
        await preset('y1')
        await reveal($('.chart'))
        const c = await box($('.chart')), before = await fields()
        await drag(c.x + c.w * .4, c.y + 160, c.x + c.w * .6)
        const dragged = await fields()
        assert.ok(dragged[0] > before[0] && dragged[1] < before[1], `拖选 ${dragged}`)
        await js(`${THUMBS}[0].focus()`)
        const values = await thumbValues()
        await key('ArrowLeft')
        assert.deepEqual(await thumbValues(), [values[0] - 1, values[1]])
        await click($('.field-icon'))
        await until(`!!${$('.cal-day')}`)
        await key('Escape')
        await until(`!${$('.cal-day')}`)
        await view(375, true)
        await go('history', { language, theme })
        await preset('y1')
        await typeInto(0, '2025-1x')
        await reveal($('.navi'))
        const state = await snapshot(), b = await box(`${THUMBS}[0]`)
        await touch('touchStart', [{ x: b.cx, y: b.cy }])
        for (let i = 1; i <= 4; i++) { await touch('touchMove', [{ x: b.cx - 8 * i, y: b.cy }]); await sleep(30) }
        assert.notDeepEqual(await thumbValues(), state.thumbs, '中断前数值没有变过')
        await touch('touchCancel', [])
        await sleep(250)
        assert.deepEqual(await snapshot(), state)
      })
    }
  }
  await check('外部请求为零', async () => assert.deepEqual(external, []))

  if (out) {
    fs.mkdirSync(out, { recursive: true })
    current = world()
    failing = new Set()
    await view(1280, false)
    for (const page of PAGES) {
      await go(page, { language: 'zh' })
      const shot = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true })
      fs.writeFileSync(path.join(out, `${page}.png`), Buffer.from(shot.data, 'base64'))
    }
    const hashes = Object.fromEntries(fs.readdirSync(path.join(dist, 'assets')).sort().map(name => [name, createHash('sha256').update(fs.readFileSync(path.join(dist, 'assets', name))).digest('hex')]))
    fs.writeFileSync(path.join(out, 'result.json'), JSON.stringify({ browser: version.product, os: `${os.type()} ${os.release()}`, node: process.version, external, results, assets: hashes }, null, 1))
  }
} catch (e) {
  results.push({ name: '脚本运行', ok: false, error: String(e.stack ?? e) })
  console.error(e)
} finally {
  const failed = results.filter(r => !r.ok).length
  console.log(`共 ${results.length} 项，失败 ${failed} 项`)
  await cleanup()
  process.exit(failed || !results.length ? 1 : 0)
}
