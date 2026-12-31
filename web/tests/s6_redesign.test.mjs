// 扫描整改 S6 V1.5 验收：灯态联合、L5、区间（按钮、拖选、滑块、日期框）、日期输入、主题。
// 挂载真实的历史页、图表组件和滑块；ECharts 用记录配置的替身。期望值在本文件手工写出。
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import { gzipSync } from 'node:zlib'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { build } from 'esbuild'
import { parse, compileScript, compileTemplate } from '@vue/compiler-sfc'
import { createSSRApp, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createApp, modelRoot, walk, tick, stubReka } from './vue_host.mjs'

const require = createRequire(import.meta.url)
const root = fileURLToPath(new URL('../', import.meta.url))
const css = readFileSync(root + 'src/style.css', 'utf8')

const bundled = (await build({
  absWorkingDir: root,
  stdin: { contents: `
    export { default as Today } from './src/pages/Today.vue'
    export { default as About } from './src/pages/About.vue'
    export { default as History } from './src/pages/History.vue'
    export { default as Sectors } from './src/pages/Sectors.vue'
    export { default as Dial } from './src/components/Dial.vue'
    export { default as Logo } from './src/components/Logo.vue'
    export { buildOption } from './src/chart.js'
    export { fitBoundaries } from './src/boundaryLabels.js'
    export { i18n, messages } from './src/i18n.js'
    export { theme, toggleTheme, applyTheme, initialTheme } from './src/theme.js'
  `, resolveDir: root },
  bundle: true, platform: 'node', format: 'cjs', write: false,
  external: ['vue', 'vue-i18n'],
  define: { 'import.meta.env.BASE_URL': '"/"' },
  plugins: [{ name: 'vue-test', setup(plugin) {
    stubReka(plugin)
    plugin.onResolve({ filter: /^echarts\// }, ({ path }) => ({ path, namespace: 'fake-echarts' }))
    plugin.onLoad({ filter: /.*/, namespace: 'fake-echarts' }, () => ({ contents: `
      export const use = () => {}
      export function init(host, theme) {
        const chart = { host, theme, disposed: false, resize() {}, dispose() { this.disposed = true },
          setOption(option) { this.option = option },
          convertFromPixel(_, x) { return x / 10 } }
        globalThis.__charts.push(chart)
        return chart
      }
      export const CanvasRenderer = 1, LineChart = 1, BarChart = 1, AxisPointerComponent = 1,
        GridComponent = 1, MarkLineComponent = 1, TooltipComponent = 1, CustomChart = 1
    `, loader: 'js' }))
    // 异步加载的包装在打包测试里不需要，直接给出图表组件本身。
    plugin.onLoad({ filter: /components\/LazyChart\.js$/ }, () => ({ contents: "export { default } from './TrendChart.vue'", loader: 'js' }))
    plugin.onLoad({ filter: /\.vue$/ }, ({ path }) => {
      const { descriptor, errors } = parse(readFileSync(path, 'utf8'), { filename: path })
      assert.deepEqual(errors, [])
      if (!descriptor.scriptSetup && !descriptor.script) return { contents: compileTemplate({ id: path, filename: path, source: descriptor.template.content }).code + '\nexport default { render }', loader: 'js' }
      return { contents: compileScript(descriptor, { id: path, inlineTemplate: true }).content, loader: 'js' }
    })
  } }],
})).outputFiles[0].text

function load() {
  const mod = { exports: {} }
  new Function('require', 'module', 'exports', bundled)(require, mod, mod.exports)
  return mod.exports
}
const M = load()
const render = async (page, props, lang = 'zh') => {
  M.i18n.global.locale.value = lang
  return renderToString(createSSRApp({ render: () => h(page, props) }).use(M.i18n))
}

// ── 灯态 ──
const row = (date, w_prime, red_display, g2, extra = {}) => ({ date, status: 'computed', w_prime, red_display,
  red_off_streak: red_display === 1 && w_prime === 0 ? 2 : 0, g2, n_prime: 1, a_prime: 4,
  tier: 'none', tier_display: red_display === 1 ? 'red' : red_display === 0 ? (g2 === 1 ? 'yellow' : 'none') : 'missing', ...extra })
function todayData(warning, lamps = { L1: 1, L2: 0, L3: 0 }) {
  const latest = { date: warning.date, spx_close: 6000, receipts: [], links: {}, L4: 0, ...lamps }
  return { latest, rows: [latest], build: { version: 'v' }, wp: { latest: warning,
    display: { schema: 'mw-wprime-display/4', forward_start: warning.date, effective_date: '2026-12-12', rows: [warning], backtest_rows: [] } } }
}
const reading = (html, key) => new RegExp(`data-reading="${key}"><dt>[^<]*</dt><dd><span class="lamp (is-\\w+)"><span class="g" aria-hidden="true">(.)</span> ([^<]*)</span>`).exec(html).slice(1)
const lampOf = (html, key) => new RegExp(`<li class="card (is-\\w+)" data-lamp="${key}">[\\s\\S]*?<span class="g" aria-hidden="true">(.)</span> ([^<]*)</span>`).exec(html).slice(1)
const colorOf = cls => new RegExp(`\\.${cls} \\{ color: var\\((--\\w+)\\); \\}`).exec(css)[1]

test('S6 类名与颜色变量：亮红、灭绿、不可判灰、黄灯黄', () => {
  assert.deepEqual(['is-on', 'is-off', 'is-un', 'is-warn'].map(colorOf), ['--red', '--green', '--muted', '--yellow'])
})

const on = ['is-on', '●', '亮'], off = ['is-off', '○', '未亮'], unknown = ['is-un', '◇', '不可判']
for (const [name, warning, expected] of [
  ['原始触发', row('2026-12-15', 1, 1, 0), { display: on, raw: on, yellow: off, badge: 'badge-triggered' }],
  ['延续期', row('2026-12-15', 0, 1, 0), { display: on, raw: off, yellow: off, badge: 'badge-held' }],
  ['正式解除', row('2026-12-15', 0, 0, 0), { display: off, raw: off, yellow: off, badge: null }],
  ['不可判', row('2026-12-15', null, null, null, { a_prime: 2, n_prime: 0 }), { display: unknown, raw: unknown, yellow: unknown, badge: 'badge-unknown' }],
  ['G2 亮', row('2026-12-15', 0, 0, 1), { display: off, raw: off, yellow: ['is-warn', '◆', '亮'], badge: 'badge-yellow' }],
]) {
  test(`S6 今日页联合用例：${name}`, async () => {
    const lamps = name === '不可判' ? { L1: 0, L2: null, L3: 0 } : undefined
    const html = await render(M.Today, { d: todayData(warning, lamps) })
    for (const key of ['display', 'raw', 'yellow']) assert.deepEqual(reading(html, key), expected[key], key)
    assert.deepEqual(lampOf(html, 'G2'), warning.g2 === 1 ? on : warning.g2 === 0 ? off : unknown)
    if (expected.badge) assert.match(html, new RegExp(`class="signal-badge ${expected.badge}"`))
    else assert.doesNotMatch(html, /data-role="red-badge"/)
    assert.equal(html.includes('◉'), name === '延续期')
    assert.equal(html.includes('解除确认 2/3'), name === '延续期')
    if (name === '不可判') {
      assert.match(html, /class="dial-missing"[^>]*>缺失</)
      assert.doesNotMatch(html, /class="dial-count"/)
    } else assert.match(html, /class="dial-count"[^>]*>1<tspan[^>]*>\/4</)
    if (name === 'G2 亮') assert.match(html, /class="signal-badge badge-yellow"[\s\S]*?◆/)
  })
}

test('S6 四种语言今日页与说明页不含 L5、MMTH，灯组恰为四盏；旧格式仍显示 L4', async () => {
  const d = todayData(row('2026-12-15', 0, 0, 0))
  for (const [lang, pack] of Object.entries(M.messages)) {
    const today = await render(M.Today, { d }, lang)
    for (const html of [today, await render(M.About, { d }, lang)]) {
      assert.doesNotMatch(html.replace(/<[^>]*>/g, ' '), /L5|MMTH/, lang)
      assert.ok(html.includes(pack.today.trigger.replaceAll('’', '’')), lang)
    }
    assert.deepEqual([...today.matchAll(/<li class="card is-\w+" data-lamp="(\w+)"/g)].map(m => m[1]), ['L1', 'L2', 'L3', 'G2'])
    const legacy = await render(M.Today, { d: { ...d, wp: undefined } }, lang)
    assert.deepEqual([...legacy.matchAll(/<li class="card is-\w+" data-lamp="(\w+)"/g)].map(m => m[1]), ['L1', 'L2', 'L3', 'L4'])
  }
  assert.equal(M.messages.zh.today.trigger, 'W′ 按 L1、L2、L3、G2 四盏判定。四盏当日均可用时，至少 2 盏亮触发原始预警 W′。')
})

// ── 挂载历史页 ──
function mountHistory(t, d, api = M) {
  const saved = ['getComputedStyle', 'ResizeObserver', '__charts', 'document'].map(k => [k, globalThis[k]])
  const tree = modelRoot(t)
  const element = { setAttribute(name, value) { this[name] = value } }
  Object.assign(globalThis, {
    document: { documentElement: element, querySelector: () => null },
    // 变量值带当前主题名，便于核对图上颜色全部来自当前主题。
    getComputedStyle: () => ({ getPropertyValue: name => `${element['data-theme'] || 'light'}:${name.slice(2)}` }),
    ResizeObserver: class { observe() {} disconnect() {} },
    __charts: [],
  })
  api.i18n.global.locale.value = 'zh'
  const app = createApp(api.History, { d }).use(api.i18n)
  app.mount(tree)
  t.after(() => {
    app.unmount()
    for (const [k, v] of saved) { if (v === undefined) delete globalThis[k]; else globalThis[k] = v }
  })
  const all = test => walk(tree).filter(test)
  const byClass = name => all(n => String(n.props.class || '').split(' ').includes(name))[0]
  const inputs = () => all(n => n.tag === 'input' && n.props.type === 'text')
  const chart = () => globalThis.__charts.at(-1)
  const host = () => all(n => n.props.role === 'img')[0]
  const pointer = (type, clientX, extra = {}) => byClass('chart-wrap').props[type]({ pointerId: 1, button: 0, clientX, currentTarget: {}, ...extra })
  const view = {
    all, byClass, chart, host,
    ready() { host().getBoundingClientRect = () => ({ left: 0, width: 3000 }) },
    dates: () => all(n => n.tag === 'th' && n.props.scope === 'row').map(n => n.text),
    chartDays: () => chart().option.xAxis[0].data,
    fields: () => inputs().map(n => n.value),
    async type(index, value) {
      const input = inputs()[index]
      input.value = value
      input.listeners.input({ target: input })
      await tick()
    },
    async drag(from, to, end = 'onPointerup') {
      pointer('onPointerdown', from * 10)
      pointer('onPointermove', to * 10)
      pointer(end, to * 10)
      await tick()
    },
    async dblclick() { byClass('chart-wrap').props.onDblclick({}); await tick() },
    // 平移块是本项目的按钮；两端是组件库滑块，替身只转发组件库会发出的新值与指针事件。
    async slide(pixels, end = 'onPointerup') {
      const handle = byClass('navi-window')
      const element = { focus() {}, parentNode: { getBoundingClientRect: () => ({ width: 3000 }) } }
      handle.props.onPointerdown({ pointerId: 2, button: 0, clientX: 0, currentTarget: element, preventDefault() {} })
      handle.props.onPointermove({ pointerId: 2, clientX: pixels })
      handle.props[end]({ pointerId: 2 })
      await tick()
    },
    async ends(values, end = 'onPointerup') {
      const slider = byClass('slider')
      slider.props.onPointerdownCapture({ pointerId: 3, button: 0 })
      slider.props['onUpdate:modelValue'](values)
      await tick()
      slider.props[end]({ pointerId: 3 })
      await tick()
    },
    // 指针拖一端手柄到指定横坐标：滑轨 3000 像素宽，组件按坐标自己换算。
    async handle(kind, x, end = 'onPointerup') {
      const thumbs = [0, 1].map(i => ({ focus() {}, getBoundingClientRect: () => ({ x: i * 1000, width: 24 }) }))
      const root = { querySelectorAll: () => thumbs, getBoundingClientRect: () => ({ left: 0, width: 3000 }) }
      const slider = byClass('slider')
      slider.props.onPointerdownCapture({ pointerId: 4, button: 0, clientX: 0, currentTarget: root, target: { closest: () => thumbs[kind === 'start' ? 0 : 1] } })
      slider.props.onPointermoveCapture({ pointerId: 4, clientX: x })
      slider.props[end]({ pointerId: 4 })
      await tick()
    },
    async key(kind, key) {
      const event = { key, preventDefault() {}, stopPropagation() {} }
      if (kind === 'window') byClass('navi-window').props.onKeydown(event)
      else all(n => n.props['data-stub'] === 'slider-thumb')[kind === 'start' ? 0 : 1].props.onKeydownCapture(event)
      await tick()
    },
    async preset(key) { all(n => n.props['data-range'] === key)[0].props.onClick(); await tick() },
    async click(text) { all(n => n.tag === 'button' && n.text === text)[0].props.onClick(); await tick() },
    pageText: () => all(n => n.tag === 'span' && /第 \d+ \/ \d+ 页/.test(n.text))[0]?.text,
  }
  return view
}

// ── 区间 ──
// 300 个工作日，从 2025-01-01 起。分界日 2025-10-04（周六，在中间）与生效日 2026-02-28（在末尾之后）只画分界线。
const weekdays = []
for (let day = new Date(Date.UTC(2025, 0, 1)); weekdays.length < 300; day.setUTCDate(day.getUTCDate() + 1)) {
  if (day.getUTCDay() % 6) weekdays.push(day.toISOString().slice(0, 10))
}
function rangeData() {
  const all = weekdays.map((date, i) => ({ ...row(date, 0, 0, 0), spx_close: 5000 + i }))
  const split = '2025-10-04'
  const forward = all.filter(r => r.date >= split)
  return { latest: forward.at(-1), rows: forward, build: { version: 'v' }, wp: { latest: forward.at(-1), display: {
    schema: 'mw-wprime-display/4', forward_start: split, effective_date: '2026-02-28',
    // 2025-12-17 缺主行
    rows: forward.filter(r => r.date !== '2025-12-17'), backtest_rows: all.filter(r => r.date < split),
  } } }
}

// 图、日期框、明细表三处都等于期望值。
function expectRange(view, from, to, count, boxes = [from, to]) {
  assert.deepEqual(view.fields(), boxes)
  const days = view.chartDays().filter(d => !['2025-10-04', '2026-02-28'].includes(d))
  assert.deepEqual([days[0], days.at(-1), days.length], [from, to, count])
  assert.equal(view.dates()[0], to)
  assert.equal(view.dates().length, Math.min(30, count))
  assert.equal(view.pageText(), count > 30 ? `第 1 / ${Math.ceil(count / 30)} 页` : undefined)
  const read = walk(view.byClass('range-read')).filter(n => n.tag !== '!').map(n => n.text).join(' ').replace(/\s+/g, ' ').trim()
  assert.equal(read, `${count} 个交易日 ${from} – ${to}`)
}
const everything = view => expectRange(view, '2025-01-01', '2026-02-24', 300, ['', ''])
async function mounted(t, api) {
  const view = mountHistory(t, rangeData(), api)
  view.ready()
  await tick()
  // 首次打开只显示最近 6 个月；原用例以全部记录为起点。
  await view.preset('all')
  return view
}
const toPage2 = view => view.click('下一页')

test('S6 五个区间按钮：起止日期与交易日数；分界日不计数，缺主行的日期计数', async t => {
  const view = await mounted(t)
  everything(view)
  assert.equal(view.chartDays().length, 302)
  for (const [key, from, count] of [['m1', '2026-01-27', 21], ['m3', '2025-11-28', 63], ['m6', '2025-09-02', 126], ['y1', '2025-03-10', 252]]) {
    await view.preset('all')
    await toPage2(view)
    await view.preset(key)
    expectRange(view, from, '2026-02-24', count)
    assert.deepEqual(view.all(n => n.props['aria-pressed'] === true).map(n => n.props['data-range']), [key])
  }
  await toPage2(view)
  await view.preset('all')
  everything(view)
})

test('S6 首次打开：宽屏最近 126 日，清除筛选与全部回到全部记录', async t => {
  const view = mountHistory(t, rangeData())
  view.ready()
  await tick()
  expectRange(view, '2025-09-02', '2026-02-24', 126)
  assert.deepEqual(view.all(n => n.props['aria-pressed'] === true).map(n => n.props['data-range']), ['m6'])
  await view.click('清除筛选')
  everything(view)
})

test('S6 历史不足所选长度时等同全部', async t => {
  const d = rangeData()
  d.wp.display.backtest_rows = []
  d.rows = d.rows.slice(-10)
  const view = mountHistory(t, d)
  await tick()
  await view.preset('m1')
  assert.deepEqual(view.fields(), ['', ''])
  assert.equal(view.dates().length, 10)
})

test('S6 拖选：正反向结果相同，2 天不生效、3 天生效，端点落在分界日时取范围内交易日', async t => {
  const view = await mounted(t)
  await toPage2(view)
  await view.drag(10, 20)
  expectRange(view, '2025-01-15', '2025-01-29', 11)
  await view.preset('all')
  await view.drag(20, 10)
  expectRange(view, '2025-01-15', '2025-01-29', 11)
  await view.preset('all')
  await view.drag(10, 11)
  everything(view)
  await view.drag(10, 12)
  expectRange(view, '2025-01-15', '2025-01-17', 3)
  await view.preset('all')
  // 图上下标 198 是分界日 2025-10-04。
  await view.drag(198, 201)
  expectRange(view, '2025-10-06', '2025-10-08', 3)
  await view.preset('all')
  await view.drag(195, 198)
  expectRange(view, '2025-10-01', '2025-10-03', 3)
})

test('S6 拖到边界外松开、系统中断、双击复原', async t => {
  const view = await mounted(t)
  await view.drag(12, -50)
  expectRange(view, '2025-01-01', '2025-01-17', 13)
  await view.drag(2, 8, 'onPointercancel')
  expectRange(view, '2025-01-01', '2025-01-17', 13)
  await view.dblclick()
  everything(view)
  await view.drag(290, 900)
  assert.equal(view.fields()[1], '2026-02-24')
})

test('S6 滑块：整体移动天数不变、到头即停；两端至少 3 天；键盘结果相同；中断恢复；回第 1 页', async t => {
  const view = await mounted(t)
  await view.preset('m1')
  await view.slide(-100)
  expectRange(view, '2026-01-13', '2026-02-10', 21)
  await view.slide(999999)
  expectRange(view, '2026-01-27', '2026-02-24', 21)
  await view.slide(-999999)
  expectRange(view, '2025-01-01', '2025-01-29', 21)
  await view.key('window', 'ArrowRight')
  expectRange(view, '2025-01-02', '2025-01-30', 21)
  await view.key('window', 'ArrowLeft')
  await view.key('window', 'ArrowLeft')
  expectRange(view, '2025-01-01', '2025-01-29', 21)
  // 指针把一端拖过另一端：停在相距 3 日处，另一端不动。
  await view.preset('m1')
  await view.handle('start', 999999)
  expectRange(view, '2026-02-20', '2026-02-24', 3)
  await view.preset('m1')
  await view.handle('end', -999999)
  expectRange(view, '2026-01-27', '2026-01-29', 3)
  // 两端键盘：左柄 End 缩到末尾 3 日，右柄 Home 缩到开头 3 日。
  await view.preset('m1')
  await view.key('start', 'End')
  expectRange(view, '2026-02-20', '2026-02-24', 3)
  await view.preset('m1')
  await view.key('end', 'Home')
  expectRange(view, '2026-01-27', '2026-01-29', 3)
  await view.preset('m1')
  await view.key('start', 'Home')
  expectRange(view, '2025-01-01', '2026-02-24', 300, ['', ''])
  await view.preset('m1')
  await view.key('end', 'End')
  expectRange(view, '2026-01-27', '2026-02-24', 21)
  await view.preset('y1')
  await toPage2(view)
  await view.ends([49, 299])
  expectRange(view, '2025-03-11', '2026-02-24', 251)
  await toPage2(view)
  const before = view.pageText()
  await view.ends([200, 299], 'onPointercancel')
  assert.equal(view.pageText(), before)
  assert.deepEqual(view.fields(), ['2025-03-11', '2026-02-24'])
  const thumbs = view.all(n => n.props['data-stub'] === 'slider-thumb')
  assert.equal(thumbs.length, 2)
  const window_ = view.byClass('navi-window')
  assert.deepEqual([window_.tag, window_.props.role], ['button', 'slider'])
})

// 中断须整体恢复：两个日期框原文（含无效内容）、已生效区间、明细页码。
test('S6 滑块中断恢复无效原文、已生效区间与页码', async t => {
  const view = await mounted(t)
  await view.preset('y1')
  await view.type(0, '2025-1x')
  await toPage2(view)
  const before = [view.fields(), view.chartDays(), view.dates(), view.pageText()]
  for (const interrupt of [() => view.ends([10, 40], 'onPointercancel'), () => view.slide(-500, 'onPointercancel')]) {
    await interrupt()
    assert.deepEqual([view.fields(), view.chartDays(), view.dates(), view.pageText()], before)
  }
  await view.ends([10, 40])
  assert.notDeepEqual(view.fields(), before[0])
})

test('S6 日期框改区间回第 1 页，数字键盘逐位输入', async t => {
  const view = await mounted(t)
  await toPage2(view)
  await view.type(0, '2025-01-15')
  await view.type(1, '20250117')
  expectRange(view, '2025-01-15', '2025-01-17', 3)
})

// ── 主题 ──
const strings = value => typeof value === 'string' ? [value] : value && typeof value === 'object' ? Object.values(value).flatMap(strings) : []
test('S6 切换主题重建图表并换全部颜色，当前区间不变', async t => {
  const api = load()
  const view = mountHistory(t, rangeData(), api)
  view.ready()
  await tick()
  await view.preset('m3')
  const before = view.chart()
  const themed = prefix => {
    const colors = strings(view.chart().option).filter(s => /^(light|dark):/.test(s))
    assert.ok(colors.length > 20)
    assert.ok(colors.every(c => c.startsWith(prefix)), prefix)
    assert.ok(!strings(view.chart().option).some(s => s.startsWith('@') || /^#|^rgba?\(/.test(s)))
  }
  themed('light:')
  api.toggleTheme()
  await tick()
  assert.equal(before.disposed, true)
  assert.notEqual(view.chart(), before)
  themed('dark:')
  expectRange(view, '2025-11-28', '2026-02-24', 63)
})

function storage(t, value) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', { value, configurable: true })
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, 'localStorage', previous)
    else delete globalThis.localStorage
  })
}
test('S6 默认浅色；保存值无效或存储不可用时用浅色；刷新后保留', async t => {
  const saved = {}
  storage(t, { getItem: key => saved[key] ?? null, setItem: (key, value) => { saved[key] = value } })
  assert.equal(M.initialTheme(), 'light')
  saved['mw-theme'] = 'auto'
  assert.equal(M.initialTheme(), 'light')
  const api = load()
  api.toggleTheme()
  assert.equal(saved['mw-theme'], 'dark')
  assert.equal(load().theme.value, 'dark')
  storage(t, { getItem: () => { throw new Error('blocked') }, setItem: () => { throw new Error('blocked') } })
  const blocked = load()
  assert.equal(blocked.theme.value, 'light')
  blocked.toggleTheme()
  assert.equal(blocked.theme.value, 'dark')
})

// ── 历史图三条记录 ──
test('S6 三条记录逐日逐行，筛选前后与价格日期对应', async t => {
  const rows = [
    { ...row('2026-12-07', 1, 1, 0), spx_close: 1 },
    { ...row('2026-12-08', 0, 1, 0), spx_close: 2 },
    { ...row('2026-12-09', 0, 0, 0), spx_close: 3 },
    { ...row('2026-12-10', 0, 0, 1), spx_close: 4 },
    { ...row('2026-12-11', null, null, 0), spx_close: 5 },
    { ...row('2026-12-14', 0, 0, null), spx_close: 6 },
    { ...row('2026-12-15', 0, 0, 0), spx_close: 7 },
  ]
  const d = { latest: rows.at(-1), rows, build: { version: 'v' }, wp: { latest: rows.at(-1), display: {
    schema: 'mw-wprime-display/4', forward_start: '2026-12-07', effective_date: '2026-12-12',
    rows: rows.slice(0, -1), backtest_rows: [{ ...row('2026-12-04', 0, 0, 0), spx_close: 0.5 }],
  } } }
  const view = mountHistory(t, d)
  // 一日一个图形；代码 2 为延续期空心格。
  const kind = (series, i) => {
    const items = series.data.filter(x => x.value[0] === i)
    if (!items.length) return '空白'
    assert.equal(items.length, 1)
    assert.equal(items[0].value[1], i)
    return items[0].value[2] === 2 ? '延续' :
      ({ 'light:red': '红亮', 'light:green': '绿灭', 'light:yellow-mark': '黄亮', 'light:hatch': '灰' })[items[0].itemStyle.color]
  }
  // 日期: [原始 W′, 展示红灯, G2]
  const expected = {
    '2026-12-04': ['绿灭', '绿灭', '绿灭'],
    '2026-12-07': ['红亮', '红亮', '绿灭'],
    '2026-12-08': ['绿灭', '延续', '绿灭'],
    '2026-12-09': ['绿灭', '绿灭', '绿灭'],
    '2026-12-10': ['绿灭', '绿灭', '黄亮'],
    '2026-12-11': ['灰', '灰', '绿灭'],
    '2026-12-12': ['空白', '空白', '空白'],
    '2026-12-14': ['绿灭', '绿灭', '灰'],
    '2026-12-15': ['灰', '灰', '灰'],
  }
  function check(days) {
    const { xAxis, series, tooltip } = view.chart().option
    assert.deepEqual(series.slice(3).map(s => s.name), ['原始预警 W′', '展示红灯', 'G2（信用利差反弹）'])
    for (const axis of xAxis) assert.deepEqual(axis.data, days)
    days.forEach((day, i) => {
      assert.deepEqual(series.slice(3).map(s => kind(s, i)), expected[day], day)
      const price = series[1].data[i] ?? series[2].data[i]
      assert.equal(price === null, day === '2026-12-12', day)
      // 提示框按横轴日期查记录：缺主行写缺失，有记录但不可判写不可判，只有分界线的日期只写日期和分界名称。
      const tip = tooltip.formatter([{ axisValue: day, dataIndex: 0 }])
      assert.ok(tip.startsWith(`{d|${day}}`), day)
      if (day === '2026-12-15') assert.equal(tip.match(/缺失/g).length, 3)
      if (day === '2026-12-11') assert.equal(tip.match(/不可判/g).length, 2)
      if (day === '2026-12-12') assert.equal(tip, '{d|2026-12-12}\n显示规则生效日')
      if (day === '2026-12-09') assert.equal(tip.match(/未亮/g).length, 3)
    })
  }
  check(Object.keys(expected))
  await view.type(0, '2026-12-08')
  check(Object.keys(expected).slice(2))
  // 明细表：延续期与不可判。
  const cells = date => walk(view.all(n => n.tag === 'tr').find(n => n.children.some(c => c.text === date)))
    .filter(n => n.tag === 'span' && String(n.props.class).startsWith('lamp '))
    .map(n => n.props.class.split(' ')[1] + ' ' + walk(n).map(x => x.text).join('').replace(/\s+/g, ''))
  assert.deepEqual(cells('2026-12-08'), ['is-on ◉亮', 'is-off ○未亮', 'is-off ○未亮'])
  assert.deepEqual(cells('2026-12-11'), ['is-un ◇不可判', 'is-un ◇不可判', 'is-off ○未亮'])
})

test('S6 旧格式只显示旧 W 一行', async t => {
  const d = todayData(row('2026-12-15', 0, 0, 0))
  d.wp = undefined
  d.rows = [{ date: '2026-12-15', spx_close: 6000, W: 1 }]
  const view = mountHistory(t, d)
  await tick()
  assert.deepEqual(view.chart().option.series.slice(3).map(s => s.name), ['记录器原始预警 W'])
})

// ── 扫描整改 S6 V2.4 ──
const ICON_LINE = "<link rel=\"icon\" type=\"image/svg+xml\" href=\"data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2032%2032%22%3E%3Crect%20width%3D%2232%22%20height%3D%2232%22%20rx%3D%227%22%20fill%3D%22%23edf2f5%22%2F%3E%3Cpath%20d%3D%22M5%2021h5l4-11%205%2015%204-8h4%22%20fill%3D%22none%22%20stroke%3D%22%23426b7a%22%20stroke-width%3D%223%22%20stroke-linejoin%3D%22round%22%2F%3E%3C%2Fsvg%3E\" />"
// 任务卡 §3.8 的 22 条，顺序为中、英、法、日，逐字抄自任务卡。
const COPY = {
  "loadError": ["数据暂时无法读取，或各文件的发布版本不一致。", "The data can’t be loaded right now, or the published files are from different versions.", "Les données ne peuvent pas être chargées pour le moment, ou les fichiers publiés proviennent de versions différentes.", "データを読み込めないか、公開ファイルのバージョンが一致していません。"],
  "freshness": ["请留意记录日期：网站不判断它是否为最近的交易日。", "Check the record date. The site does not verify that it is the most recent trading day.", "Vérifiez la date du relevé : le site ne détermine pas s’il s’agit de la séance la plus récente.", "記録日をご確認ください。直近の取引日かどうかは、当サイトでは判定しません。"],
  "tier.red": ["红灯亮", "Red light on", "Voyant rouge allumé", "赤ランプが点灯"],
  "tier.yellow_red_unknown": ["黄灯亮，红灯不可判", "Yellow light on, red light unknown", "Voyant jaune allumé, voyant rouge indéterminé", "黄ランプ点灯、赤ランプは判定不可"],
  "tier.none": ["红灯、黄灯均未亮", "Red and yellow lights off", "Voyants rouge et jaune éteints", "赤ランプ・黄ランプともに消灯"],
  "tier.missing": ["当日灯态不可判", "Light status unknown for the day", "État des voyants indéterminé pour la séance", "当日のランプ状態は判定不可"],
  "today.counts": ["可用的 {available} 盏组成灯中，亮 {lit} 盏。", "Component lights: {lit} on, {available} available.", "Voyants composants : {lit} allumé(s), {available} disponible(s).", "利用可能な構成ランプ {available} 個のうち、{lit} 個が点灯しています。"],
  "today.hold": ["原始 W′ 已连续 {days} 个交易日未亮。防闪烁维持中，满 3 日红灯熄灭。", "Raw W′ has been off for {days} trading day(s) in a row. Under the anti-flicker rule, the red light turns off on the third.", "W′ brut est éteint depuis {days} séance(s) consécutive(s). Selon la règle anti-clignotement, le voyant rouge s’éteint à la troisième.", "原警報 W′ は {days} 取引日連続で消灯しています。ちらつき防止ルールにより、3 日目に赤ランプが消灯します。"],
  "history.drag": ["在图上横向拖动可选定时间段，也可使用下方滑块。", "Drag across the chart to select a period, or use the slider below.", "Faites glisser sur le graphique pour choisir une période, ou utilisez le curseur ci-dessous.", "チャート上を横にドラッグして期間を選択できます。下のスライダーも使えます。"],
  "history.redShade": ["深红底纹：原始 W′ 当日触发。浅红底纹：展示红灯处于延续期。", "Darker red: raw W′ triggered that day. Lighter red: the displayed red light is being held on.", "Rouge soutenu : W′ brut déclenché ce jour-là. Rouge clair : voyant rouge affiché maintenu.", "濃い赤：原警報 W′ が当日点灯。薄い赤：表示上の赤ランプが点灯を継続中。"],
  "history.onlyLit": ["只看亮灯日", "Lit days only", "Séances avec voyant allumé", "点灯日のみ"],
  "history.recordNote": ["分界前的收盘价取自冻结回测，之后取自逐日记录。数据缺失处和分界处不连线。", "Closes before the boundary come from the frozen backtest, later ones from the daily records. The line breaks at the boundary and at missing values.", "Avant la séparation, les clôtures proviennent du test rétrospectif figé ; ensuite, des relevés quotidiens. Le tracé s’interrompt à la séparation et aux valeurs manquantes.", "境界より前の終値は固定済みバックテスト、以後は日次記録によるものです。境界と欠損箇所では線をつなぎません。"],
  "history.missingShade": ["灰色斜纹：当日有灯不可判。", "Gray hatching: a light is unknown that day.", "Hachures grises : un voyant est indéterminé ce jour-là.", "灰色の斜線：判定不可のランプがある日。"],
  "history.prevMonth": ["上个月", "Previous month", "Mois précédent", "前の月"],
  "history.nextMonth": ["下个月", "Next month", "Mois suivant", "次の月"],
  "history.dense": ["区间较长，灯只标出亮灯和不可判的日子，空白为未亮或当日无记录。缩短区间可逐日查看。", "For long periods, only lit and unknown days are marked; blank means off or no record. Shorten the period to see every day.", "Sur une longue période, seules les séances allumées ou indéterminées sont marquées ; un vide signifie éteint ou sans relevé. Réduisez la période pour voir chaque séance.", "期間が長い場合は、点灯日と判定不可の日だけを表示し、空白は消灯または記録なしを示します。期間を短くすると 1 日ごとに確認できます。"],
  "market.tempNote": ["温度从 −4 到 +4，表示各标的在自身历史中的相对位置。", "Temperature runs from −4 to +4 and shows where each instrument sits within its own history.", "La température, de −4 à +4, situe chaque instrument dans son propre historique.", "温度は −4 から +4 で、各銘柄の自身の履歴内での相対位置を示します。"],
  "market.mixed": ["各行记录日不同，以行内日期为准。", "Record dates differ by row. Refer to the date shown on each row.", "Les dates diffèrent selon les lignes : reportez-vous à celle de chaque ligne.", "記録日は行ごとに異なります。各行の日付をご確認ください。"],
  "market.universe": ["仅统计登记在册的标普 100 成分股。名单有幸存者与调整滞后，仅用于观察。", "Covers registered S&P 100 constituents only. The list is subject to survivorship bias and delayed updates, and is for observation only.", "Porte uniquement sur les composantes enregistrées du S&P 100. La liste comporte un biais de survivance et des retards de mise à jour ; elle sert à l’observation.", "登録済みの S&P 100 構成銘柄のみを集計しています。生存者バイアスと構成変更の反映遅れがあり、観測用です。"],
  "forecast.note": ["未来 20 个交易日的年化波动预报。检验使用已观察过的留出期，不是盲测。", "Annualized volatility forecast for the next 20 trading days. It was tested on a holdout period that had already been observed, not in a blind test.", "Prévision de volatilité annualisée sur les 20 prochaines séances. Elle a été testée sur une période de validation déjà observée, et non en aveugle.", "今後 20 取引日の年率換算ボラティリティ予測です。検証には既に観察済みのホールドアウト期間を使用しており、ブラインドテストではありません。"],
  "verify.local": ["是否按时由本机台账判断，网站未核验。公开仓库的链接指向可变引用，内容可能更新。", "Timeliness is assessed by the local ledger and is not verified by this site. Repository links point to mutable references, so their content may change.", "Le respect du délai est estimé par le registre local et n’est pas vérifié par le site. Les liens du dépôt pointent vers des références modifiables, dont le contenu peut changer.", "期限内かどうかはローカル台帳による判定で、当サイトでは検証していません。公開リポジトリへのリンクは変更可能な参照を指すため、内容が変わることがあります。"],
  "verify.timely": ["是否按时（本机判断）", "On time (local assessment)", "Dans les délais (estimation locale)", "期限内かどうか（ローカル判定）"],
}
// §3.8 约束第 2 点所列、不得改动的各键（基线 2c5e165d）。
const KEPT = {
  "disclaimer": ["衡量市场压力，不预测市场方向，不构成投资建议。公开历史始于 2024 年。", "Measures pressure. Does not predict market direction. Not financial advice. Public history starts in 2024.", "Mesure la pression sans prédire la direction du marché. Ceci ne constitue pas un conseil financier. L’historique public commence en 2024.", "市場の圧力を測定します。市場の方向を予測するものではなく、投資助言でもありません。公開履歴は2024年からです。"],
  "term.red": ["红灯", "Red light", "Voyant rouge", "赤ランプ"],
  "term.yellow": ["黄灯", "Yellow light", "Voyant jaune", "黄ランプ"],
  "term.raw": ["原始预警 W′", "Raw warning W′", "Alerte brute W′", "原警報 W′"],
  "term.g2": ["G2（信用利差反弹）", "G2 (Credit-spread rebound)", "G2 (rebond des écarts de crédit)", "G2（信用スプレッドの反発）"],
  "term.display": ["展示红灯", "Displayed red light", "Voyant rouge affiché", "表示上の赤ランプ"],
  "term.b0": ["防闪烁维持规则", "Anti-flicker rule", "Règle anti-clignotement", "ちらつき防止ルール"],
  "term.falseAlarm": ["误报", "False alarm", "Fausse alerte", "誤警報"],
  "term.backtest": ["回测", "Backtest", "Test rétrospectif", "バックテスト"],
  "term.record": ["逐日记录", "Daily record", "Relevé quotidien", "日次記録"],
  "term.attestation": ["存证", "Attestation", "Attestation", "証跡"],
  "term.legacy": ["旧显示口径", "Previous display rule", "Ancienne règle d’affichage", "旧表示ルール"],
  "rule": ["原始预警 W′ 亮起时，网站显示红灯。此后需连续 3 个交易日确认 W′ 未亮，红灯于第 3 日熄灭。这是防闪烁维持规则，用于减少短暂闪烁，不表示买回时机。期间某日 W′ 数据缺失，当日显示不可判，连续计数重新开始。红灯延续期间，原始 W′ 当日可能已经未亮。", "The site displays a red light when the raw warning W′ turns on. The light turns off on the third consecutive trading day with W′ confirmed off. This anti-flicker rule reduces brief changes and does not indicate when to buy back. If W′ is missing, the display is unknown that day and the count resets. W′ can already be off while the displayed red light stays on.", "Le site affiche un voyant rouge quand l’alerte brute W′ s’allume. Le voyant s’éteint à la troisième séance consécutive où W′ est confirmé éteint. Cette règle anti-clignotement réduit les changements brefs et n’indique pas quand racheter. Si W′ manque, l’affichage est indéterminé ce jour-là et le compteur repart à zéro. W′ peut déjà être éteint alors que le voyant rouge affiché reste allumé.", "原警報 W′ が点灯すると、サイトに赤ランプを表示します。その後、W′ の消灯が3取引日連続で確認された場合、3日目に赤ランプが消灯します。このちらつき防止ルールは短期間の点滅を抑えるためのもので、買い戻しの時期を示すものではありません。途中で W′ が欠損した日は判定不可と表示し、連続日数を数え直します。表示上の赤ランプが点灯中でも、当日の W′ は既に消灯していることがあります。"],
  "study": ["两级组合（红灯＋黄灯）未通过预先登记的统计检验；W′ 尚无前瞻验证结论。亮灯描述当前风险状态，不表示即将下跌。", "The two-tier combination of red and yellow lights did not pass its preregistered statistical test. W′ has no forward validation conclusion yet. A light describes current risk and does not predict an imminent decline.", "La combinaison du voyant rouge et du voyant jaune n’a pas réussi le test statistique préenregistré. W′ n’a pas encore de conclusion de validation prospective. Un voyant décrit le risque actuel sans annoncer une baisse imminente.", "赤ランプと黄ランプの組み合わせは事前登録された統計検定を通過していません。W′ の前向き検証についてはまだ結論が出ていません。点灯は現在のリスク状態を示し、間近な下落を予告するものではありません。"],
  "today.trigger": ["W′ 按 L1、L2、L3、G2 四盏判定。四盏当日均可用时，至少 2 盏亮触发原始预警 W′。", "W′ is based on four lights: L1, L2, L3 and G2. When all four are available that day, at least 2 lights on trigger raw warning W′.", "W′ repose sur quatre voyants : L1, L2, L3 et G2. Lorsque les quatre sont disponibles ce jour-là, au moins 2 voyants allumés déclenchent l’alerte brute W′.", "W′ は L1、L2、L3、G2 の 4 つのランプで判定します。当日に 4 つすべてが利用可能で、そのうち 2 つ以上が点灯すると、原警報 W′ が点灯します。"],
  "today.releaseReset": ["风险条件重新成立，解除确认已重置", "Risk conditions returned. The release check has reset.", "Les conditions de risque sont de nouveau réunies. La vérification de l’extinction a été réinitialisée.", "リスク条件が再び成立し、消灯確認をリセットしました。"],
  "market.externalNote": ["日期为取值对应的交易日。部分指标可能沿用此前数据。", "Dates refer to the trading days of the readings. Some indicators may use earlier data.", "Les dates correspondent aux séances observées. Certains indicateurs peuvent reprendre des données antérieures.", "日付は観測対象の取引日です。一部の指標は以前のデータを使用することがあります。"],
  "about.raw": ["原始预警与展示", "Raw warning and display", "Alerte brute et affichage", "原警報と表示"],
  "about.exit": ["数据完整时，展示红灯比原始 W′ 晚 2 个交易日熄灭。", "With complete data, the displayed red light turns off two trading days after raw W′ turns off.", "Lorsque les données sont complètes, le voyant rouge affiché s’éteint deux séances après W′ brut.", "データがそろっている場合、表示上の赤ランプは原警報 W′ の消灯より2取引日遅れて消灯します。"],
  "about.g2": ["黄灯直接转述 G2。G2 表示信用利差从低位明显回升。", "The yellow light reports G2 directly. G2 marks a pronounced rebound in credit spreads from a low level.", "Le voyant jaune restitue directement G2. G2 indique un rebond marqué des écarts de crédit depuis un niveau bas.", "黄ランプは G2 の値をそのまま示します。G2 は信用スプレッドが低水準から大きく反発したことを示します。"],
  "about.records": ["回测、逐日记录与存证", "Backtests, daily records and attestations", "Tests rétrospectifs, relevés quotidiens et attestations", "バックテスト、日次記録、証跡"],
  "about.separation": ["回测是在事后按规则计算的历史，时间存证仅对应正式记录的公开载荷。", "Backtests are calculated retrospectively. Timestamp attestations apply to the public payloads of formal records.", "Les tests rétrospectifs sont calculés a posteriori. L’horodatage atteste les données publiques des relevés formels.", "バックテストは事後計算です。時刻証跡は正式記録の公開ペイロードに対応します。"],
  "about.panels": ["行业与个股口径", "Sector and stock measures", "Mesures sectorielles et individuelles", "セクターと個別銘柄の指標"],
  "about.bases": ["收益用含分红再投资的总回报序列；价格位置用拆股调整收盘。SPY 与行业 ETF 同批下载，行业温度记录日可能与个股不同。个股连续落后本地 SPY 最新交易日至少 5 个交易日会标为停更。", "Returns use total returns with reinvested dividends. Price levels use split-adjusted closes. SPY and sector ETFs are downloaded together. Sector temperatures may have different dates from stock records. Updates are marked suspended when a stock is at least five trading days behind the latest local SPY date.", "Les rendements totaux incluent les dividendes réinvestis. Les cours de clôture sont ajustés des divisions. SPY et les ETF sectoriels sont téléchargés ensemble. Les dates des températures sectorielles peuvent différer de celles des actions. La mise à jour d’une action est signalée comme suspendue après un retard d’au moins cinq séances sur la dernière date locale du SPY.", "リターンは配当再投資込みの総収益を用い、価格水準には株式分割調整済みの終値を用います。SPY とセクター ETF は同時に取得します。セクター温度の記録日は個別銘柄と異なる場合があります。ローカルの SPY 最新日から5取引日以上遅れた銘柄は更新停止と表示します。"],
  "trendR.label": ["长期趋势", "Long-term trend", "Tendance longue", "長期トレンド"],
  "trendR.on": ["下行条件成立", "Downtrend condition met", "Condition baissière réunie", "下降条件が成立"],
  "trendR.off": ["下行条件未成立", "Downtrend condition not met", "Condition baissière non réunie", "下降条件は未成立"],
  "trendR.missing": ["数据不足，无法判断", "Insufficient data to assess", "Données insuffisantes pour évaluer", "データ不足のため判定不可"],
  "trendR.badge": ["试运行指标｜独立验证结果不可评", "Trial indicator — Independent validation could not be assessed", "Indicateur à l’essai — Résultat de la validation indépendante non évaluable", "試行指標｜独立検証は評価不可"],
  "trendR.disclaimer": ["仅反映长期价格趋势，不改变红黄灯，不代表买卖时机。", "Reflects long-term price trend only. Does not change red or yellow lights and does not indicate buy or sell timing.", "Reflète uniquement la tendance longue des cours. Ne modifie pas les voyants rouge et jaune et n’indique aucun moment d’achat ou de vente.", "長期的な価格トレンドのみを示します。赤・黄ランプは変更せず、売買タイミングを示すものではありません。"],
  "trendR.reviewNote": ["{reviewMonth} 复盘。", "Review scheduled for {reviewMonth}.", "Réexamen prévu en {reviewMonth}.", "{reviewMonth} に見直し予定。"],
  "trendR.colHeader": ["长期趋势（试运行）", "Long-term trend (trial)", "Tendance longue (essai)", "長期トレンド（試行）"],
  "trendR.source.backfill": ["回算", "Backfill", "Rétrocalcul", "遡及計算"],
  "trendR.source.forward": ["前瞻", "Forward", "Suivi", "運用開始後の記録"],
  "trendR.aboutTitle": ["长期趋势（试运行）", "Long-term trend (trial)", "Tendance longue (essai)", "長期トレンド（試行）"],
  "trendR.aboutDef": ["长期趋势 R 定义：标普 500 收盘低于 200 日均线，且 200 日均线低于 20 个交易日前时，下行条件成立（R=1）；否则下行条件未成立（R=0）；窗口内任一数据缺失时显示数据不足，无法判断。", "Long-term trend R definition: the downtrend condition is met (R=1) when the S&P 500 close is below its 200-day moving average and the 200-day moving average is below its level 20 trading days earlier; otherwise it is not met (R=0). Any missing value in the window is shown as insufficient data.", "Définition de la tendance longue R : la condition baissière est réunie (R=1) lorsque la clôture du S&P 500 est inférieure à sa moyenne mobile à 200 séances et que celle-ci est inférieure à son niveau 20 séances plus tôt ; sinon elle n’est pas réunie (R=0). Toute donnée manquante dans la fenêtre affiche des données insuffisantes.", "長期トレンド R の定義：S&P 500 終値が200日移動平均線を下回り、かつ200日移動平均線が20取引日前を下回る場合に下降条件成立（R=1）、それ以外は未成立（R=0）とします。期間内に欠損がある場合はデータ不足のため判定不可と表示します。"],
  "description": ["美股大盘与行业观察，展示波动率、信用利差、市场宽度及逐日预警记录。", "US market and sector observations, including volatility, credit spreads, market breadth and daily alert records.", "Suivi du marché américain et des secteurs, de la volatilité, des écarts de crédit, de la participation et des alertes quotidiennes.", "米国市場と業種別の動向、ボラティリティ、信用スプレッド、市場の広がり、日々の警報記録を表示します。"],
}
test('S6 V2.4 四语文字与任务卡逐字一致，约束所列各键与基线相同', () => {
  assert.equal(Object.keys(COPY).length, 22)
  for (const [i, lang] of ['zh', 'en', 'fr', 'ja'].entries()) {
    for (const [key, values] of [...Object.entries(COPY), ...Object.entries(KEPT)]) {
      assert.equal(key.split('.').reduce((o, k) => o[k], M.messages[lang]), values[i], `${lang} ${key}`)
    }
  }
})

test('S6 V2.4 构建体积：全部脚本与入口脚本的 gzip 上限', () => {
  const dir = root + 'dist/assets/'
  const sizes = readdirSync(dir).filter(name => name.endsWith('.js')).map(name => [name, gzipSync(readFileSync(dir + name), { level: 9 }).length])
  const entry = sizes.filter(([name]) => /^index-.*\.js$/.test(name))
  assert.equal(entry.length, 1)
  assert.ok(entry[0][1] <= 125000, `入口 ${entry[0][1]}`)
  const total = sizes.reduce((sum, [, size]) => sum + size, 0)
  assert.ok(total <= 380000, `脚本合计 ${total}`)
})

// 按给定窗口宽度另装一份模块；返回的 resize 模拟转屏或改变窗口。
function sized(t, width) {
  const saved = [globalThis.innerWidth, globalThis.addEventListener]
  let listener
  globalThis.innerWidth = width
  globalThis.addEventListener = (name, fn) => { if (name === 'resize') listener = fn }
  const api = load()
  const restore = () => { [globalThis.innerWidth, globalThis.addEventListener] = saved }
  restore()
  return { api, async resize(next) {
    const previous = globalThis.innerWidth
    globalThis.innerWidth = next
    listener()
    globalThis.innerWidth = previous
    await tick()
  } }
}
const lane = (view, k) => view.chart().option.series[3 + k]
const laneDays = (view, k) => lane(view, k).data.map(x => x.value[0])

test('S6 V2.4 首次打开：窄屏 63 日，记录不足时为全部', async t => {
  const { api } = sized(t, 375)
  const view = mountHistory(t, rangeData(), api)
  view.ready()
  await tick()
  expectRange(view, '2025-11-28', '2026-02-24', 63)
})

// 生成 n 个工作日，灯值按下标给定。分界日取最后一天之后，全部为回测行。
function laneData(n, value = () => ({})) {
  const backtest = weekdays.concat(Array.from({ length: 200 }, (_, i) => new Date(Date.UTC(2027, 0, 1 + i)).toISOString().slice(0, 10)))
    .slice(0, n).map((date, i) => ({ ...row(date, 0, 0, 0), spx_close: 5000 + i, ...value(i) }))
  const latest = { ...row('2028-01-03', 0, 0, 0), spx_close: 1 }
  return { latest, rows: [], build: { version: 'v' }, wp: { latest, display: {
    schema: 'mw-wprime-display/4', forward_start: '2028-01-03', effective_date: weekdays[0], rows: [], backtest_rows: backtest } } }
}
// 三条记录的图形按替身坐标算出横向范围：每日一个，相邻不相交。
function extents(view, k, band) {
  const series = lane(view, k)
  return series.data.map(item => {
    const api = { value: d => item.value[d], size: () => [band, 0], coord: ([x]) => [x * band, 0], visual: () => 'c' }
    const shape = series.renderItem({ coordSys: { y: 0, height: 18 } }, api)
    const boxes = (shape.children ?? [shape]).map(({ type, shape: s }) => type === 'circle' ? [s.cx - s.r, s.cx + s.r]
      : type === 'line' ? [Math.min(s.x1, s.x2), Math.max(s.x1, s.x2)] : [s.x, s.x + s.width])
    return [Math.min(...boxes.map(b => b[0])), Math.max(...boxes.map(b => b[1]))]
  })
}

test('S6 V2.4 灯逐日分开：连续 5 日同亮、同灭各是 5 个互不相交的图形', async t => {
  const view = mountHistory(t, laneData(10, i => i < 5 ? { w_prime: 1, red_display: 1, g2: 1 } : {}))
  view.ready()
  await tick()
  for (const band of [3, 8, 40]) {
    for (let k = 0; k < 3; k++) {
      assert.deepEqual(laneDays(view, k), [0, 1, 2, 3, 4, 5, 6, 7, 8, 9])
      assert.ok(lane(view, k).data.every(x => x.value[0] === x.value[1]))
      const boxes = extents(view, k, band)
      boxes.forEach((box, i) => { if (i) assert.ok(box[0] > boxes[i - 1][1], `band ${band} lane ${k} day ${i}`) })
    }
  }
})

for (const [width, limit] of [[1280, 410], [375, 90]]) {
  test(`S6 V2.4 密集显示阈值 ${limit}/${limit + 1} 日（窗口 ${width}）`, async t => {
    // 下标 3 亮，下标 5 不可判，下标 7 延续，其余未亮。
    const value = i => i === 3 ? { w_prime: 1, red_display: 1 } : i === 5 ? { w_prime: null, red_display: null, g2: null }
      : i === 7 ? { w_prime: 0, red_display: 1 } : {}
    for (const count of [limit, limit + 1]) {
      const { api } = sized(t, width)
      // 占位数含一个只为分界线插入的日期。
      const view = mountHistory(t, laneData(count - 1, value), api)
      view.ready()
      await tick()
      await view.preset('all')
      const note = () => view.all(n => n.props['data-role'] === 'dense-note').length
      const dense = count > limit
      assert.equal(view.chartDays().length, count)
      assert.equal(note(), dense ? 1 : 0)
      assert.deepEqual(laneDays(view, 1), dense ? [3, 5, 7] : [...Array(count - 1).keys()])
      assert.deepEqual(laneDays(view, 0), dense ? [3, 5] : [...Array(count - 1).keys()])
    }
  })
}

test('S6 V2.4 改变窗口宽度跨过阈值时切换，缩短区间后说明消失', async t => {
  const { api, resize } = sized(t, 1280)
  const view = mountHistory(t, laneData(200), api)
  view.ready()
  await tick()
  await view.preset('all')
  const note = () => view.all(n => n.props['data-role'] === 'dense-note').length
  assert.equal(note(), 0)
  await resize(375)
  assert.equal(note(), 1)
  assert.equal(lane(view, 0).data.length, 0)
  await view.preset('m1')
  assert.equal(note(), 0)
  assert.equal(lane(view, 0).data.length, 21)
})

test('S6 V2.4 今日小图：缺主行写缺失、不可判写不可判；旧格式只画旧 W 一条', async () => {
  const rows = [{ ...row('2026-12-14', 0, 0, 0), spx_close: 1 }, { ...row('2026-12-15', null, null, null), spx_close: 2 }, { ...row('2026-12-16', 0, 0, 0), spx_close: 3 }]
  const d = { latest: rows.at(-1), rows, build: { version: 'v' }, wp: { latest: rows.at(-1), display: {
    schema: 'mw-wprime-display/4', forward_start: '2026-12-14', effective_date: null, rows: [rows[1], rows[2]], backtest_rows: [] } } }
  const option = (await renderedChart(d))
  const tip = day => option.tooltip.formatter([{ axisValue: day }])
  assert.equal(tip('2026-12-14').match(/缺失/g).length, 2)
  assert.equal(tip('2026-12-15').match(/不可判/g).length, 2)
  assert.equal(tip('2026-12-16').match(/未亮/g).length, 2)
  const legacy = await renderedChart({ ...d, wp: undefined, rows: rows.map(r => ({ date: r.date, spx_close: r.spx_close, W: 1 })) })
  assert.deepEqual(legacy.series.slice(3).map(s => s.name), ['记录器原始预警 W'])
  assert.deepEqual(legacy.series[3].data.map(x => x.value[0]), [0, 1, 2])
})
// 今日页的图表是异步组件：挂载后等替身图表出现。
async function renderedChart(d) {
  const saved = ['getComputedStyle', 'ResizeObserver', '__charts', 'document'].map(k => [k, globalThis[k]])
  Object.assign(globalThis, { document: { documentElement: { setAttribute() {} }, querySelector: () => null },
    getComputedStyle: () => ({ getPropertyValue: name => name.slice(2) }), ResizeObserver: class { observe() {} disconnect() {} }, __charts: [] })
  M.i18n.global.locale.value = 'zh'
  const tree = modelRoot({ after() {} })
  const app = createApp(M.Today, { d }).use(M.i18n)
  app.mount(tree)
  for (let i = 0; i < 20 && !globalThis.__charts.length; i++) await tick()
  const option = globalThis.__charts.at(-1).option
  app.unmount()
  for (const [k, v] of saved) { if (v === undefined) delete globalThis[k]; else globalThis[k] = v }
  return option
}

test('S6 V2.4 小条逐日对应记录；G2 只取分界日起的逐日记录', async () => {
  const rows = Array.from({ length: 40 }, (_, i) => ({ ...row(weekdays[i], 0, 0, i % 2), spx_close: i }))
  const split = weekdays[22]
  const forward = rows.filter(r => r.date >= split)
  const ledger = rows.map((r, i) => ({ date: r.date, spx_close: r.spx_close, L1: i % 3 === 0 ? 1 : i % 3 === 1 ? 0 : null, L2: 0, L3: 0, receipts: [], links: {} }))
  const d = { latest: ledger.at(-1), rows: ledger, build: { version: 'v' }, wp: { latest: forward.at(-1), display: {
    schema: 'mw-wprime-display/4', forward_start: split, effective_date: null,
    // 删去分界后一行：不得用回测补上。
    rows: forward.filter(r => r.date !== weekdays[30]), backtest_rows: rows } } }
  const html = await render(M.Today, { d })
  const trail = key => [...new RegExp(`<li class="card [\\w-]+" data-lamp="${key}">[\\s\\S]*?<div class="trail"[^>]*>(.*?)</div>`).exec(html)[1].matchAll(/<i class="(is-\w+)/g)].map(m => m[1])
  assert.deepEqual(trail('L1'), ledger.slice(-30).map(r => r.L1 === 1 ? 'is-on' : r.L1 === 0 ? 'is-off' : 'is-un'))
  assert.deepEqual(trail('G2'), forward.map(r => r.date === weekdays[30] ? 'is-un' : r.g2 ? 'is-on' : 'is-off'))
  assert.equal(trail('G2').length, 18)
})

test('S6 V2.4 仪表弧段数随灯数，逐盏区分亮、灭、不可判且互不重叠；旧格式中心为 W', async () => {
  for (const values of [[1, 0, null, 1], [1, 0, null, 1, 0]]) {
    const lamps = values.map((value, i) => ({ key: `K${i}`, value }))
    const html = await render(M.Dial, { lamps, lit: 2, available: 4, name: 'W′' })
    const groups = [...html.matchAll(/<g class="(is-\w+)" data-lamp="(\w+)">[\s\S]*?<path class="dial-arc" d="([^"]*)"/g)]
    assert.deepEqual(groups.map(g => [g[2], g[1]]), lamps.map(x => [x.key, x.value === 1 ? 'is-on' : x.value === 0 ? 'is-off' : 'is-un']))
    // 弧段起止角：第 i 段占 [i·360/n+4, (i+1)·360/n−4]。
    groups.forEach((g, i) => {
      const [x, y] = /^M([\d.]+) ([\d.]+)/.exec(g[3]).slice(1).map(Number)
      const angle = (Math.atan2(y - 230, x - 230) * 180 / Math.PI + 450) % 360
      assert.ok(Math.abs(angle - (i * 360 / values.length + 4)) < .1, `${values.length} ${i} ${angle}`)
    })
  }
  const d = todayData(row('2026-12-15', 0, 0, 0))
  d.wp = undefined
  d.rows = [{ ...d.latest, W: 0, n_lit: 1, n_available: 4 }]
  d.latest = d.rows[0]
  const legacy = await render(M.Today, { d })
  assert.match(legacy, /class="dial-name"[^>]*>W</)
  assert.doesNotMatch(legacy.replace(/<[^>]*>/g, ' '), /W′/)
})

test('S6 V2.4 读屏与提示属性里没有 L5、MMTH', async () => {
  const d = todayData(row('2026-12-15', 0, 0, 0))
  for (const lang of Object.keys(M.messages)) {
    for (const page of [M.Today, M.About]) {
      const html = await render(page, { d }, lang)
      for (const [, value] of html.matchAll(/\s(?:aria-[\w-]+|title|alt)="([^"]*)"/g)) assert.doesNotMatch(value, /L5|MMTH/, lang)
    }
  }
})

test('S6 V2.4 站点标志是固定图形；标签页图标行不变', async () => {
  const first = await render(M.Logo, {})
  assert.equal(await render(M.Logo, { value: 1, lamps: [1, 1] }).then(x => x.replace(/ (value|lamps)="[^"]*"/g, '')), first)
  assert.match(first, /aria-hidden="true"/)
  assert.doesNotMatch(first, /is-on|is-off|fill=|stroke=|opacity/)
  assert.ok(readFileSync(root + 'index.html', 'utf8').includes(ICON_LINE))
})

test('S6 V2.4 筛选后价格逐日对应，明细全部日期按倒序翻页给出', async t => {
  const view = await mounted(t)
  await view.preset('m6')
  const days = view.chartDays(), { series } = view.chart().option
  days.forEach((day, i) => {
    const got = [series[1].data[i], series[2].data[i]].map(x => x?.value ?? x).find(x => x != null)
    const index = weekdays.indexOf(day)
    assert.equal(got, index < 0 ? undefined : 5000 + index, day)
  })
  const seen = []
  for (let page = 0; page < 5; page++) {
    seen.push(...view.dates())
    if (page < 4) await view.click('下一页')
  }
  assert.deepEqual(seen, weekdays.slice(-126).reverse())
})

test('S6 V2.4 光标在中间时输入与删除不自动补连字符、不改其他内容', async t => {
  const view = await mounted(t)
  const input = view.all(n => n.tag === 'input' && n.props.type === 'text')[0]
  const edit = async (value, caret) => {
    input.selectionStart = caret
    input.value = value
    input.listeners.input({ target: input })
    await tick()
    return view.fields()[0]
  }
  assert.equal(await edit('20250115', 3), '20250115')
  assert.equal(await edit('2025115', 4), '2025115')
  assert.equal(await edit('2025011', 7), '2025-01-1')
})

test('S6 V2.4 日历选定起止日期后写回日期框并回到第 1 页，错误提示消失', async t => {
  const view = await mounted(t)
  await view.type(0, '2025-1x')
  await view.click('下一页')
  const calendar = () => view.all(n => n.props['data-stub'] === 'popover-trigger')[0]
  calendar().props.onClick()
  await tick()
  view.all(n => n.props['data-stub'] === 'calendar')[0].props['onUpdate:modelValue']({ start: '2025-01-15', end: '2025-01-17' })
  await tick()
  expectRange(view, '2025-01-15', '2025-01-17', 3)
  assert.equal(view.all(n => n.props.role === 'alert').length, 0)
  assert.equal(view.all(n => n.props['data-stub'] === 'popover').length, 0)
})

test('S6 V2.4 图表初始化主题与换主题后的颜色：历史图、今日小图、行业两图', async t => {
  const codes = 'SPY QQQ IWM SMH XLK XLF XLE XLV XLI XLY XLP XLU XLB'.split(' ')
  const hash = 'a'.repeat(64)
  const s = { available: true, as_of: '2026-11-27', source_sha256: hash, units: codes.map(unit => ({ unit, date: '2026-11-27' })) }
  const history = { available: true, as_of: s.as_of, latest_sha256: hash,
    units: Object.fromEntries(codes.map(code => [code, [{ date: '2026-11-27', close: 100, temp: 1 }]])) }
  for (const [page, props, count] of [['History', { d: rangeData() }, 1], ['Today', { d: rangeData() }, 1], ['Sectors', { s, history }, 2]]) {
    const api = load()
    const saved = ['getComputedStyle', 'ResizeObserver', '__charts', 'document'].map(k => [k, globalThis[k]])
    const element = { setAttribute(name, value) { this[name] = value } }
    Object.assign(globalThis, { document: { documentElement: element, querySelector: () => null },
      getComputedStyle: () => ({ getPropertyValue: name => `${element['data-theme'] || 'light'}:${name.slice(2)}` }),
      ResizeObserver: class { observe() {} disconnect() {} }, __charts: [] })
    api.applyTheme('light')
    const app = createApp(api[page], props).use(api.i18n)
    app.mount(modelRoot(t))
    const live = () => globalThis.__charts.filter(c => !c.disposed && c.option)
    for (let i = 0; i < 20 && live().length < count; i++) await tick()
    const check = prefix => {
      assert.equal(live().length, count, page)
      for (const { theme } of live()) {
        for (const axis of [theme.categoryAxis, theme.valueAxis]) {
          assert.deepEqual([axis.axisLabel.color, axis.axisLine.lineStyle.color, axis.axisTick.lineStyle.color, axis.splitLine.lineStyle.color],
            ['muted', 'tick', 'tick', 'rule'].map(name => `${prefix}:${name}`), page)
        }
        assert.deepEqual([theme.tooltip.backgroundColor, theme.tooltip.textStyle.color], [`${prefix}:raised`, `${prefix}:ink`], page)
      }
      if (page === 'Sectors') assert.deepEqual(live().map(c => c.option.series[0].lineStyle.color), [`${prefix}:line`, `${prefix}:temp`])
    }
    check('light')
    api.toggleTheme()
    await tick()
    check('dark')
    app.unmount()
    for (const [k, v] of saved) { if (v === undefined) delete globalThis[k]; else globalThis[k] = v }
  }
})

test('S6 V2.4 价格点：只有前后都无价的日期带圆点，有相邻价格的日期是纯数值', () => {
  const prices = [10, 11, null, 12, null, 13, 14]
  const rows = prices.map((spx_close, i) => ({ date: weekdays[i], spx_close, source: 'record', w_prime: 0, g2: 0, red_display: 0 }))
  const option = M.buildOption({ rows, days: rows.map(r => r.date), lanes: [], red: r => r.red_display, t: k => k, decimal: String, laneText: () => '' }).option
  assert.deepEqual(option.series[2].data, [10, 11, null, { value: 12, symbol: 'circle' }, null, 13, 14])
  assert.deepEqual(option.series[1].data, Array(7).fill(null))
})

test('S6 V2.4 分界文字按实际宽度限位，长名称换行并加高', () => {
  const measure = text => text.length * 7
  const option = { xAxis: [{ data: Array.from({ length: 10 }, (_, i) => String(i)) }], grid: [{ left: 46, right: 10, top: 90 }],
    series: [{ markLine: { data: [0, 5, 9].map(i => ({ xAxis: String(i), label: { formatter: 'Entrée en vigueur de la règle\n2026-12-07' } })) } }] }
  for (const width of [307, 150]) {
    const { option: fitted, extra } = M.fitBoundaries(option, width, '', measure)
    fitted.series[0].markLine.data.forEach(({ xAxis, label }) => {
      const size = Math.max(...label.formatter.split('\n').map(measure))
      const x = 46 + (Number(xAxis) + .5) / 10 * (width - 56)
      const left = (label.align === 'left' ? x : x - size) + label.offset[0]
      assert.ok(left >= 0 && left + size <= width, `${width} ${xAxis} ${left} ${size}`)
    })
    assert.equal(extra > 0, width === 150)
    assert.equal(fitted.grid[0].top, 90 + extra)
  }
})
