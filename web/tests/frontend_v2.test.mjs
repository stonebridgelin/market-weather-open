// 实际编译 Vue 页面，用渲染结果核对语言、公开投影和显示行为。
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { build } from 'esbuild'
import { parse, compileScript } from '@vue/compiler-sfc'
import { createSSRApp, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { node, createApp, modelRoot, walk, tick, stubReka } from './vue_host.mjs'

const require = createRequire(import.meta.url)
const root = fileURLToPath(new URL('../', import.meta.url))
const bundle = await build({
  absWorkingDir: root,
  stdin: { contents: `
    export { default as MarketTable } from './src/components/MarketTable.vue'
    export { default as Today } from './src/pages/Today.vue'
    export { default as History } from './src/pages/History.vue'
    export { default as Sectors } from './src/pages/Sectors.vue'
    export { default as Stocks } from './src/pages/Stocks.vue'
    export { default as About } from './src/pages/About.vue'
    export { default as Verify } from './src/pages/Verify.vue'
    export { i18n, initialLocale, languages, messages } from './src/i18n.js'
  `, resolveDir: root },
  bundle: true, platform: 'node', format: 'cjs', write: false,
  external: ['vue', 'vue-i18n'],
  define: { 'import.meta.env.BASE_URL': '"/market-weather-web/"' },
  plugins: [{ name: 'vue-test', setup(plugin) {
    stubReka(plugin)
    plugin.onLoad({ filter: /\.vue$/ }, ({ path }) => {
      if (path.endsWith('TrendChart.vue')) return { contents: `
        import { h } from 'vue'
        export default { props: ['option'], setup(p) { return () => h('div', { id: 'chart' },
          JSON.stringify({ dates: [p.option.xAxis].flat()[0].data, series: p.option.series })) } }
      `, loader: 'js' }
      const { descriptor, errors } = parse(readFileSync(path, 'utf8'), { filename: path })
      assert.deepEqual(errors, [])
      return { contents: compileScript(descriptor, { id: path, inlineTemplate: true }).content, loader: 'js' }
    })
  } }],
})
const mod = { exports: {} }
new Function('require', 'module', 'exports', bundle.outputFiles[0].text)(require, mod, mod.exports)
const { Today, History, Sectors, Stocks, About, Verify, i18n, initialLocale, languages, messages } = mod.exports
const render = async (page, props, lang = 'zh') => {
  i18n.global.locale.value = lang
  return renderToString(createSSRApp({ render: () => h(page, props) }).use(i18n))
}

const held = { date: '2026-11-27', status: 'computed', w_prime: 0, red_display: 1,
  red_off_streak: 2, g2: 0, n_prime: 1, a_prime: 4, tier: 'none', tier_display: 'red' }
const latest = { date: held.date, spx_close: 6445.67, L1: 1, L2: 0, L3: 0, receipts: [], links: {} }
const fixture = {
  latest, rows: [{ date: '2026-11-25', spx_close: null }, { date: '2026-11-26', spx_close: 6446 }, latest],
  build: { version: '7'.repeat(64) },
  wp: { latest: held, display: {
    schema: 'mw-wprime-display/4', forward_start: '2026-11-25', effective_date: '2026-12-12',
    rows: [{ ...held, date: '2026-11-25' }, held],
    backtest_rows: [{ ...held, date: '2026-11-24', w_prime: 1, spx_close: 6440 }],
  } },
}

function leaves(obj, prefix = '') {
  return Object.fromEntries(Object.entries(obj).flatMap(([key, value]) =>
    typeof value === 'object' ? Object.entries(leaves(value, prefix + key + '.')) : [[prefix + key, value]]))
}
test('四包键、插值变量完全一致且每条文案均非空', () => {
  const reference = leaves(messages.zh)
  for (const pack of Object.values(messages)) {
    const actual = leaves(pack)
    assert.deepEqual(Object.keys(actual).sort(), Object.keys(reference).sort())
    for (const [key, text] of Object.entries(actual)) {
      assert.ok(text.trim(), key)
      assert.deepEqual([...new Set(text.match(/\{\w+\}/g))].sort(), [...new Set(reference[key].match(/\{\w+\}/g))].sort(), key)
    }
  }
})
function withLocaleStorage(t, getItem) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', { value: { getItem }, configurable: true })
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, 'localStorage', previous)
    else delete globalThis.localStorage
  })
}

test('首次访问与读取失败均默认英文，语言菜单按任务卡排序', t => {
  let saved = null
  const navigator = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
  Object.defineProperty(globalThis, 'navigator', { value: { languages: ['ja-JP'] }, configurable: true })
  t.after(() => {
    if (navigator) Object.defineProperty(globalThis, 'navigator', navigator)
    else delete globalThis.navigator
  })
  withLocaleStorage(t, () => {
    if (saved === undefined) throw new Error('blocked')
    return saved
  })
  assert.equal(initialLocale(), 'en')
  saved = 'invalid'
  assert.equal(initialLocale(), 'en')
  saved = undefined
  assert.equal(initialLocale(), 'en')
  assert.equal(i18n.global.fallbackLocale.value, 'en')
  assert.deepEqual(Object.values(languages), ['English', '中文', 'Français', '日本語'])
})
test('优先采用用户手动保存的语言', t => {
  withLocaleStorage(t, key => {
    assert.equal(key, 'mw-language')
    return 'fr'
  })
  assert.equal(initialLocale(), 'fr')
})

function todayWithWarning(warning, previous) {
  const d = { ...fixture, wp: { ...fixture.wp, latest: warning } }
  const rows = previous ? [{ ...previous, date: fixture.rows.at(-2).date }, warning] : [warning]
  d.wp.display = { ...d.wp.display, rows }
  return d
}

test('四语言延续期显示第 2 日解除确认，原始触发当天没有延续徽章', async () => {
  const checks = { zh: '解除确认 2/3', en: 'Release check 2/3',
    fr: 'Vérification de l’extinction 2/3', ja: '消灯確認 2/3' }
  for (const [lang, text] of Object.entries(checks)) {
    const html = await render(Today, { d: todayWithWarning(held) }, lang)
    assert.match(html, /class="signal-badge badge-held"/)
    assert.ok(html.includes(text))
    const triggered = await render(Today, { d: todayWithWarning({ ...held, w_prime: 1, red_off_streak: 0 }) }, lang)
    assert.match(triggered, /class="signal-badge badge-triggered"/)
    assert.doesNotMatch(triggered, /data-role="release-check"/)
  }
})

test('延续期同时有 G2 时，在同一组内并列两个徽章', async () => {
  const html = await render(Today, { d: todayWithWarning({ ...held, g2: 1 }) })
  const badges = /<div class="signal-badges">(.*?)<\/div>/.exec(html)?.[1]
  assert.ok(badges)
  assert.match(badges, /data-role="red-badge"[\s\S]+data-role="yellow-still-on"/)
  assert.ok(badges.includes('黄灯 G2 仍亮'))
  assert.doesNotMatch(await render(Today, { d: todayWithWarning(held) }), /data-role="yellow-still-on"/)
})

test('前一交易日处于延续期且 W′ 当日重新触发时提示重置，缺行时不推断', async () => {
  const triggered = { ...held, status: 'computed', w_prime: 1, red_off_streak: 0 }
  const resumed = await render(Today, { d: todayWithWarning(triggered, held) })
  assert.match(resumed, /data-role="release-reset"[^>]*>风险条件重新成立，解除确认已重置/)
  for (const previous of [undefined, triggered, { ...held, red_display: null, w_prime: null }]) {
    const html = await render(Today, { d: todayWithWarning(triggered, previous) })
    assert.doesNotMatch(html, /data-role="release-reset"/)
  }
})

test('语言包不使用安全或风险已解除的表述', () => {
  const prohibited = /安全|风险已解除|safe to buy|risk (?:is )?cleared|sans risque|risque écarté|リスクが解消/i
  for (const pack of Object.values(messages)) {
    for (const text of Object.values(leaves(pack))) assert.doesNotMatch(text, prohibited)
  }
})

for (const lang of Object.keys(messages)) test(`${lang}：今日、历史、说明和核验区分公开概念`, async () => {
  const text = messages[lang]
  const today = await render(Today, { d: fixture }, lang)
  assert.ok(today.includes(text.term.display) && today.includes(text.term.raw))
  assert.ok(today.includes(text.off) && today.includes(text.on) && today.includes('data-role="b0-hold"'))
  assert.ok(today.includes('2026-11-27') && !today.includes('reason_text'))
  const history = await render(History, { d: fixture }, lang)
  for (const phrase of [text.history.recordStart, text.history.effective, text.term.raw, text.history.redShade,
    text.term.record, text.term.backtest, text.history.gap, '2026-11-25', '2026-12-12']) assert.ok(history.includes(phrase), phrase)
  const about = await render(About, {}, lang)
  assert.ok(about.includes(text.about.exit))
  const verify = await render(Verify, { d: fixture }, lang)
  assert.ok(verify.includes('summary-en.md') && verify.includes('llms-en.txt'))
})

test('尚未计算与封存不可判分别显示；忽略后端中文原因', async () => {
  const waiting = status => ({ ...fixture, wp: { ...fixture.wp, latest: {
    ...held, status, reason: status === 'not_computed' ? status : 'deadline_sealed',
    reason_text: '中文后台字段不应渲染', red_off_streak: null, red_display: null, w_prime: null, tier_display: 'missing',
  } } })
  const pending = await render(Today, { d: waiting('not_computed') }, 'en')
  const sealed = await render(Today, { d: waiting('sealed_missing') }, 'en')
  assert.ok(pending.includes('Pending calculation'))
  assert.ok(sealed.includes('Sealed without a calculation') && !sealed.includes('Pending calculation'))
  assert.ok(!sealed.includes('中文后台字段'))
})

test('历史图两段价格断开，红底与两根日期标线独立，颜色取自主题变量', async () => {
  const history = await render(History, { d: fixture })
  const encoded = history.match(/id="chart"[^>]*>([^<]+)/)[1]
  const { dates, series } = JSON.parse(encoded.replaceAll('&quot;', '"').replaceAll('&amp;', '&'))
  assert.deepEqual(dates, ['2026-11-24', '2026-11-25', '2026-11-26', '2026-11-27', '2026-12-12'])
  // 孤立的价格点带圆点样式，取值不变。
  assert.deepEqual(series[1].data.map(x => x?.value ?? x), [6440, null, null, null, null])
  assert.deepEqual(series[2].data.map(x => x?.value ?? x), [null, null, 6446, 6445.67, null])
  assert.equal(series[1].connectNulls, false)
  assert.equal(series[2].connectNulls, false)
  assert.deepEqual(series[2].markLine.data.map(x => x.xAxis), ['2026-11-25', '2026-12-12'])
  // 底纹按连续区段给出，按日期下标取所在区段。
  const shade = i => series[0].data.find(x => x.value[0] <= i && x.value[1] >= i).itemStyle.color
  assert.equal(shade(0), '@shade-strong')
  assert.equal(shade(3), '@shade-weak')
  assert.equal(series[1].lineStyle.color, '@line-back')
  assert.equal(series[2].lineStyle.color, '@line')
  assert.deepEqual(series.filter(x => x.type === 'scatter'), [])
})

test('行业候选只显示已签候选值，翻译波动等级，输入单元缺失进入不可用状态', async () => {
  const units = ['SPY','QQQ','IWM','SMH','XLK','XLF','XLE','XLV','XLI','XLY','XLP','XLU','XLB'].map(unit => ({ unit, date: held.date }))
  const s = { available: true, units, forecast: { status: 'candidate', level: '正常', vol20_forecast: .173, model: 'B1+VIX' } }
  const html = await render(Sectors, { s }, 'fr')
  assert.ok(html.includes('Normal') && html.includes('17,3') && !html.includes('正常'))
  const degraded = await render(Sectors, { s: { ...s, forecast: { ...s.forecast, status: 'observation', reason: 'vix_missing_degraded' } } }, 'fr')
  assert.ok(!degraded.includes('17,3'))
  const invalid = await render(Sectors, { s: { ...s, units: units.slice(1) } }, 'fr')
  assert.ok(invalid.includes(messages.fr.reason.units_invalid) && !invalid.includes('<table'))
})

test('B21-C01 行业表仅固定 Ticker 列，名称并在代码下方', async () => {
  const units = 'SPY QQQ IWM SMH XLK XLF XLE XLV XLI XLY XLP XLU XLB'.split(' ')
    .map(unit => ({ unit, date: held.date }))
  const html = await render(Sectors, { s: { available: true, units } }, 'en')
  const headers = [...html.matchAll(/<th class="identifier"[^>]*><button[^>]*>([^<]*)/g)]
  assert.deepEqual(headers.map(match => match[1].trim()), ['Ticker'])
  const body = [...html.matchAll(/<tr>([\s\S]*?)<\/tr>/g)].slice(1)
  assert.equal(body.length, units.length)
  for (const [, row] of body) {
    assert.equal(row.match(/<th\b/g)?.length, 1)
    const heading = /<th scope="row">([\s\S]*?)<\/th>/.exec(row)[1]
    const code = /<button[^>]*>([^<]+)<\/button>/.exec(heading)[1]
    assert.ok(units.some(unit => unit.unit === code))
    const name = messages.en.sector[code].replaceAll('&', '&amp;')
    assert.equal(/<span class="row-name">([^<]*)<\/span>/.exec(heading)[1], name, code)
  }
})

test('个股列表代码排序；无效温度窗不输出表；无效日期保持缺失', async () => {
  const stock = ticker => ({ ticker, gics_sector: '信息技术', status: 'ok', temp_window_n: 756, temp_score: 0, date: '2026-02-30' })
  const s = { available: true, stocks: [stock('AAA'), stock('A')].reverse(), summary: {} }
  const html = await render(Stocks, { s }, 'en')
  assert.ok(html.includes('Information technology') && html.includes('Missing') && !html.includes('2026-02-30'))
  assert.ok(html.indexOf('>A</button>') < html.indexOf('>AAA</button>'))
  assert.doesNotMatch(html, /id="chart"/)
  const breadth_history = Array.from({ length: 260 }, (_, i) => ({
    date: new Date(Date.UTC(2026, 0, i+1)).toISOString().slice(0,10),
    n_valid_ma50: 100, n_above_ma50: 65, n_valid_ma200: 96, n_above_ma200: 24,
  }))
  for (const lang of ['zh','en','fr','ja']) {
    const view = await render(Stocks, { s: { ...s, breadth_history } }, lang)
    assert.ok(view.includes('101') && view.includes(messages[lang].market.breadthChart))
    const encoded = view.match(/id="chart"[^>]*>([^<]+)/)[1]
    const chart = JSON.parse(encoded.replaceAll('&quot;', '"'))
    assert.equal(chart.dates.length, 252)
    assert.deepEqual(chart.series.map(line => line.data.at(-1)), [65,25])
    assert.equal(chart.series[0].markLine.data[0].yAxis, 50)
  }
  const bad = await render(Stocks, { s: { ...s, stocks: [{ ...stock('A'), temp_window_n: -1 }] } }, 'en')
  assert.ok(bad.includes(messages.en.reason.field_invalid) && !bad.includes('<table'))
})

const { MarketTable } = mod.exports
const marketProps = {
  idField: 'ticker',
  columns: [
    { key: 'ticker', label: 'market.ticker', format: row => row.ticker },
    { key: 'temp', label: 'market.temperature', format: row => String(row.temp), temp: true },
  ],
  rows: Array.from({ length: 9 }, (_, i) => ({ ticker: 'X' + i, temp: i - 4 })),
}

test('M21 九档温度刻度条颜色与数字（色阶数值不变）', async () => {
  const html = await render(MarketTable, marketProps)
  const gauges = [...html.matchAll(/<span class="gauge">([\s\S]*?)<\/svg><b>(-?\d)<\/b><\/span>/g)]
  assert.equal(gauges.length, 9)
  // 以五个已登记锚点独立重算中间档，避免在渲染验收中手抄中间颜色。
  const stops = ['185783', 'a9dfff', 'f2f3f5', 'ffc080', 'bd5900']
    .map(hex => hex.match(/../g).map(pair => Number.parseInt(pair, 16)))
  gauges.forEach(([, svg, score], i) => {
    assert.equal(Number(score), i - 4)
    const stop = Math.floor(i / 2)
    const expected = '#' + stops[stop].map((channel, j) =>
      i % 2 ? Math.round((channel + stops[stop + 1][j]) / 2) : channel)
      .map(channel => channel.toString(16).padStart(2, '0')).join('')
    const fills = [...svg.matchAll(/style="fill:(#\w{6});"/g)].map(match => match[1])
    assert.deepEqual(fills, Array(Math.abs(i - 4) || 1).fill(expected), score)
  })
})

test('M21 静态入口、四语灯名、行业等级与收据字段', async () => {
  const index = readFileSync(root+'index.html','utf8')
  assert.match(index, /<html lang="en">/)
  assert.ok(index.includes('content="'+messages.en.description+'"'))
  const units = 'SPY QQQ IWM SMH XLK XLF XLE XLV XLI XLY XLP XLU XLB'.split(' ').map(unit=>({unit,date:held.date}))
  const receipt = { tsa:'TSA-X', gen_time:'08:00Z', conservative_time:'08:01Z', tsr_file:'row.tsr', valid:'True', evidence:'证据不足' }
  for (const [lang,pack] of Object.entries(messages)) {
    const today = await render(Today,{d:fixture},lang)
    assert.match(pack.lamps.L1,/SPX.*200/)
    assert.match(pack.lamps.L2,/隐含波动率|Implied volatility|Volatilité implicite|インプライド・ボラティリティ/)
    assert.match(pack.lamps.L2,/VIX/)
    assert.doesNotMatch(pack.lamps.L2,/动量|momentum|dynamique|モメンタム/i)
    assert.match(pack.lamps.L3,/RV20.*RV252/)
    assert.match(pack.lamps.L4,/旧|Legacy|Ancien/)
    assert.equal(pack.lamps.L5, undefined)
    assert.doesNotMatch(today.replace(/<[^>]*>/g, ' '), /L5|MMTH/)
    for (const text of [pack.lamps.L1,pack.lamps.L2,pack.lamps.L3,pack.term.g2,'US/ET']) assert.ok(today.includes(text),text)
    const legacy = await render(Today, { d: { ...fixture, wp: undefined } }, lang)
    assert.ok(legacy.includes(pack.lamps.L4))
    assert.ok(!today.includes(pack.lamps.L4) && !legacy.includes(pack.term.g2))
    const d = {...fixture, latest:{...latest,links:{payload:'https://example.invalid/a',day_list:'http://bad'},
      receipts:[receipt,{...receipt,valid:'False',evidence:'compromised'},{...receipt,valid:'future',evidence:'ok'}]}}
    const verify = await render(Verify,{d},lang)
    for (const value of [...Object.keys(receipt).map(k=>pack.receipt[k]),pack.receipt.accepted,pack.receipt.insufficient,
      pack.receipt.rejected,pack.receipt.compromised,pack.receipt.ok,
      'future','TSA-X','08:00Z','08:01Z','row.tsr','https://example.invalid/a',pack.verify.unavailable]) assert.ok(verify.includes(value),value)
    assert.doesNotMatch(verify, /<a(?![^>]*href=)[ >]|http:\/\/bad/)
    if (lang !== 'zh') assert.ok(!verify.includes('证据不足'))
    for (const [i,level] of ['平静','正常','偏高','风暴','calm','normal','elevated','storm','other'].entries()) {
      const s = {available:true, units, forecast:{status:'candidate',level}}
      const html = await render(Sectors,{s},lang)
      assert.ok(html.includes('<dt>'+pack.forecast.level+'</dt><dd>'+(i===8 ? pack.missing : pack.forecast['level'+i%4])+'</dd>'))
      assert.ok(html.includes('US/ET'))
    }
  }
})

function mounted(t, page, props, tree = node('root')) {
  i18n.global.locale.value = 'en'
  const app = createApp(page,props).use(i18n)
  app.mount(tree)
  t.after(() => app.unmount())
  return tag => walk(tree).filter(n => n.tag === tag)
}

test('M21 历史日期草稿、图表与明细保留上次有效结果，清除回第一页', async t => {
  const earlier = Array.from({ length: 31 }, (_, i) => ({
    date: '2024-01-' + String(i + 1).padStart(2, '0'), spx_close: 4900, w_prime: 0, g2: 0, red_display: 0,
  }))
  const display = { ...fixture.wp.display, backtest_rows: [...earlier, ...fixture.wp.display.backtest_rows] }
  const d = { ...fixture, wp: { ...fixture.wp, display } }
  const all = mounted(t, History, { d }, modelRoot(t))
  const [start,end] = all('input')
  const type = async (n,value) => { n.value = value; n.listeners.input({target:n}); await tick() }
  const dates = () => all('th').filter(n=>n.props.scope==='row').map(n=>n.text)
  const chart = () => JSON.parse(all('div').find(n=>n.props.id==='chart').text).dates
  const initial = dates(), points = chart()
  assert.equal(initial.length, 30)
  const next = () => all('button').find(n => n.text === messages.en.history.next)
  next().props.onClick()
  await tick()
  const second = dates()
  assert.equal(second.length, 5)
  assert.equal(start.props.type,'text')
  assert.equal(start.props.inputmode, 'numeric')
  for (const invalid of [
    'abc', '1900-02-29', '2025-02-29', '2026-02-30', '2026-04-31', '20261301',
    '0000-01-01', '2026-1-01', '202611255', '2026/11/25',
  ]) {
    await type(start,invalid)
    assert.equal(start.props['aria-invalid'],true)
    assert.equal(start.props['aria-describedby'],'date-error')
    assert.ok(all('p').some(n=>n.props.role==='alert' && walk(n).map(x=>x.text).join('').includes('Filter not applied')))
    assert.deepEqual(dates(), second)
    assert.deepEqual(chart(),points)
  }
  for (const [valid, expectedRows] of [
    ['0001-01-01', 30], ['2000-02-29', 30], ['2024-02-29', 4], ['2026-11-25', 3], [' 20261125 ', 3],
  ]) {
    await type(start, valid)
    assert.equal(start.props['aria-invalid'], false)
    assert.equal(dates().length, expectedRows)
  }
  // 逐位输入：每次在现有显示值末尾追加一个字符。
  const typeKeys = async (text) => {
    await type(start, '')
    for (const char of text) await type(start, start.value + char)
  }
  await type(start, '')
  const whole = dates(), allPoints = chart()
  for (const invalid of [
    'abc', '1900-02-29', '2025-02-29', '2026-02-30', '2026-04-31', '20261301',
    '0000-01-01', '2026-1-01', '2026/11/25',
  ]) {
    await typeKeys(invalid)
    assert.equal(start.props['aria-invalid'], true, invalid)
    assert.deepEqual(dates(), whole, invalid)
    assert.deepEqual(chart(), allPoints, invalid)
  }
  // 唯一例外：第 8 位时已是有效日期，先按它筛选；第 9 位后报错并保留文字。
  await typeKeys('20261125')
  assert.equal(start.value, '2026-11-25')
  const filteredRows = dates(), filteredPoints = chart()
  assert.equal(filteredRows.length, 3)
  await type(start, start.value + '5')
  assert.equal(start.value, '2026-11-255')
  assert.equal(start.props['aria-invalid'], true)
  assert.deepEqual(dates(), filteredRows)
  assert.deepEqual(chart(), filteredPoints)
  // 中间修改：光标不在末尾时不补 "-"。
  start.selectionStart = 4
  await type(start, '202611-25')
  assert.equal(start.value, '202611-25')
  assert.equal(start.props['aria-invalid'], false)
  delete start.selectionStart
  // 逐个退格到空：每步只少一个字符。
  await type(start, '2026-11-25')
  for (let text = '2026-11-25'; text;) {
    text = text.slice(0, -1)
    await type(start, text)
    assert.equal(start.value, text)
  }
  assert.deepEqual(dates(), initial)
  await type(start, ' 20261125 ')
  start.props.onBlur()
  await tick()
  assert.equal(start.value, '2026-11-25')
  const last = chart()
  await type(end,'20261124')
  assert.ok(end.props['aria-invalid'] && start.props['aria-invalid'])
  assert.deepEqual(chart(),last)
  assert.equal(dates().length,3)
  await type(end,'9999-12-31')
  assert.equal(end.props['aria-invalid'],false)
  await type(start, '   ')
  assert.deepEqual(dates(), initial)
  next().props.onClick()
  await tick()
  assert.deepEqual(dates(), second)
  await type(start,'bad')
  all('button').find(n=>n.text==='Clear filters').props.onClick()
  await tick()
  assert.deepEqual(dates(),initial)
  assert.deepEqual(chart(),points)
  assert.ok(!all('p').some(n=>n.props.id==='date-error'))
})

test('M21 详情面板关联与关闭焦点，排序及翻页', async t => {
  const rows = Array.from({length:31},(_,i)=>({ticker:'X'+String(i).padStart(2,'0'),temp:0}))
  const all = mounted(t,MarketTable,{...marketProps,rows})
  const button = all('button').find(n=>n.text==='X00')
  const id = button.props['aria-controls']
  assert.ok(id && all('div').some(n=>n.props.id===id && n.props['aria-live']==='polite'))
  await button.props.onClick({currentTarget:button})
  await tick()
  assert.equal(button.props['aria-expanded'],true)
  const close = all('button').find(n=>n.text==='Close details')
  assert.equal(close.getRootNode().activeElement, close)
  close.props.onClick()
  await tick()
  assert.equal(button.getRootNode().activeElement, button)
  assert.equal(button.props['aria-expanded'],false)
  all('button').find(n=>n.props.class==='sort').props.onClick()
  await tick()
  assert.ok(all('th').some(n=>n.props['aria-sort']==='ascending'))
  all('button').find(n => n.props.class === 'sort').props.onClick()
  await tick()
  assert.ok(all('th').some(n => n.props['aria-sort'] === 'descending'))
  all('button').find(n=>n.text===messages.en.history.next).props.onClick()
  await tick()
  assert.equal(all('button').filter(n=>n.props.class==='text-button').length,1)
})

test('S4 行业快照与走势图错配时不显示走势图，页面带外部指标日期说明', async () => {
  const codes = 'SPY QQQ IWM SMH XLK XLF XLE XLV XLI XLY XLP XLU XLB'.split(' ')
  const hash = 'a'.repeat(64)
  const s = { available: true, as_of: '2026-11-27', source_sha256: hash, units: codes.map(unit => ({ unit, date: held.date })) }
  const history = { available: true, as_of: s.as_of, latest_sha256: hash,
    units: Object.fromEntries(codes.map(code => [code, [{ date: '2026-11-27', close: 100, temp: 1 }]])) }
  for (const lang of Object.keys(messages)) {
    const matched = await render(Sectors, { s, history }, lang)
    assert.match(matched, /id="chart"/)
    assert.ok(matched.includes(messages[lang].market.externalNote.replaceAll("'", '&#39;')), lang)
  }
  for (const patch of [{ latest_sha256: 'b'.repeat(64) }, { as_of: '2026-11-28' }]) {
    assert.doesNotMatch(await render(Sectors, { s, history: { ...history, ...patch } }), /id="chart"/)
  }
  // 双方哈希都缺不算匹配。
  assert.doesNotMatch(await render(Sectors, { s: { ...s, source_sha256: undefined }, history: { ...history, latest_sha256: undefined } }), /id="chart"/)
})

test('S21 参数只覆盖本次语言，英文页面无中文或全角标点', async t => {
  withLocaleStorage(t, () => 'fr')
  const saved = globalThis.location
  t.after(() => { if (saved) globalThis.location = saved; else delete globalThis.location })
  for (const lang of ['en','fr','ja','zh','invalid']) {
    globalThis.location = {search:'?lang=' + lang}
    assert.equal(initialLocale(),lang === 'invalid' ? 'fr' : lang)
    const page = await render(Today,{d:fixture},initialLocale())
    assert.equal(page.includes('See the four lights'),lang === 'en')
  }
  globalThis.location = {search:''}
  assert.equal(initialLocale(),'fr')
  for (const page of [Today, History, About, Verify, Stocks, Sectors]) {
    const html = await render(page,{d:fixture, s:{available:false}},'en')
    assert.doesNotMatch(html.replace(/<[^>]*>/g,''),/[\p{Script=Han}：（），；。]/u)
  }
})

test('S21 伴侣页禁止项及实时读数', async () => {
  const html = readFileSync(root+'dist/four-lights/index.html','utf8')
  assert.equal(html, readFileSync(root+'src/four-lights/index.html','utf8'))
  assert.doesNotMatch(html,/[\p{Script=Han}：（），；。]|<form|<input|<dialog|<iframe|<script\s|mailto:|[\w.]+@[\w.]|alert\(|prompt\(|confirm\(|window\.open|subscribe|buy|payment|donat|advertis|total return|backtest|analytics|cookie|storage|location|beacon|CAUTION|\bMIT\b/iu)
  assert.deepEqual([...html.matchAll(/href="([^"]+)"/g)].map(x=>x[1]),['../?lang=en#/today','../?lang=en#/today','../?lang=en#/verify','https://github.com/stonebridgelin/market-weather-site'])
  const script = html.match(/<script>([\s\S]+?)<\/script>/)[1]
  async function run(date,red_display) {
    const reading = {children:[],replaceChildren(...items){this.children=items},append(x){this.children.push(x)}}
    const doc = {getElementById:()=>reading,createElement:()=>({append(){}})}
    const files = {latest:{row:{date:'2026-12-29',L1:1,L2:0,L3:0}}, wprime_display:{rows:[{date,g2:0,red_display,w_prime:0}]}}
    const fetch = async name=>({ok:!!date,json:()=>files[name.split('/').at(-1).split('.')[0]]})
    await new Function('document','fetch',script.replace('Promise.all','return Promise.all'))(doc,fetch)
    return reading.children.map(x=>x.textContent).join('')
  }
  assert.equal(await run(null,1),'')
  assert.equal(await run('2026-12-28',1),'')
  assert.match(await run('2026-12-29',1),/RED.*Lights on: 1.*three consecutive/)
  assert.match(await run('2026-12-29',0),/CLEAR/)
  assert.match(await run('2026-12-29',null),/UNKNOWN/)
})
