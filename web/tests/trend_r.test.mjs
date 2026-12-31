// 长期趋势 R 试运行前端测试（V2.2 任务卡第七节）：
// - 四语言键集一致与标注完整
// - 只看 build.json 的 trend_display 开关（即使缓存/接口存在旧 trend_r.json 也不读不显）
// - 关闭时今日/历史/说明三处同步隐藏
// - 红灯灭且 R=1、红灯亮且 R=0 独立显示互不覆盖
// - 中性样式与窄屏不截断、图上不加底色
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { build } from 'esbuild'
import { stubReka } from './vue_host.mjs'
import { parse, compileScript } from '@vue/compiler-sfc'
import { createSSRApp, h } from 'vue'
import { renderToString } from 'vue/server-renderer'

const require = createRequire(import.meta.url)
const root = fileURLToPath(new URL('../', import.meta.url))
const bundle = await build({
  absWorkingDir: root,
  stdin: { contents: `
    export { default as Today } from './src/pages/Today.vue'
    export { default as History } from './src/pages/History.vue'
    export { default as About } from './src/pages/About.vue'
    export { loadTrendR } from './src/data.js'
    export { i18n, messages } from './src/i18n.js'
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
          JSON.stringify({ series: p.option.series })) } }
      `, loader: 'js' }
      const { descriptor, errors } = parse(readFileSync(path, 'utf8'), { filename: path })
      assert.deepEqual(errors, [])
      return { contents: compileScript(descriptor, { id: path, inlineTemplate: true }).content, loader: 'js' }
    })
  } }],
})
const mod = { exports: {} }
new Function('require', 'module', 'exports', bundle.outputFiles[0].text)(require, mod, mod.exports)
const { Today, History, About, loadTrendR, i18n, messages } = mod.exports

const render = async (page, props, lang = 'zh') => {
  i18n.global.locale.value = lang
  return renderToString(createSSRApp({ render: () => h(page, props) }).use(i18n))
}

function makeFixture({ trendDisplay = true, redDisplay = 0, rVal = 1, degraded = false } = {}) {
  const wpLatest = {
    date: '2026-12-15', status: 'computed', w_prime: redDisplay, red_display: redDisplay,
    red_off_streak: 0, g2: 0, n_prime: redDisplay ? 2 : 0, a_prime: 4,
    tier: redDisplay ? 'red' : 'none', tier_display: redDisplay ? 'red' : 'none',
  }
  const latest = { date: '2026-12-15', spx_close: 6100.5, L1: redDisplay, L2: 0, L3: 0, receipts: [], links: {} }
  return {
    latest,
    rows: [
      { date: '2026-12-14', spx_close: 6090 },
      latest,
    ],
    build: { version: '7'.repeat(64), trend_display: trendDisplay },
    wp: {
      latest: wpLatest,
      display: {
        schema: 'mw-wprime-display/4',
        forward_start: '2026-12-15',
        effective_date: '2026-12-12',
        rows: [wpLatest],
        backtest_rows: [{ ...wpLatest, date: '2026-12-14', spx_close: 6090 }],
      },
    },
    trendR: trendDisplay ? {
      schema: 'mw-trend-r/1',
      effective_date: '2026-12-15',
      review_date: '2027-12-15',
      backfill_sha256: 'a'.repeat(64),
      formula_sha256: '88c767324dac63a364739b3a83984e2f9844976b41d2c969d35b8eefb8900e7f',
      degraded,
      rows: [
        { date: '2026-12-14', r: 0, source: 'backfill' },
        { date: '2026-12-15', r: rVal, source: 'forward' },
      ],
    } : {
      // 故意在 trendDisplay=false 时保留旧 trendR 对象，验证前端严格以 build.trend_display 为准
      schema: 'mw-trend-r/1',
      degraded: false,
      rows: [{ date: '2026-12-15', r: 1, source: 'forward' }],
    },
  }
}

test('loadTrendR 在 build.trend_display=false 时不发起 fetch（忽略缓存/残留 trend_r.json）', async () => {
  let called = 0
  const prevFetch = globalThis.fetch
  globalThis.fetch = async () => {
    called++
    return {
      ok: true,
      json: async () => ({
        schema: 'mw-trend-r/1',
        version: 'v-test',
        degraded: false,
        effective_date: '2026-12-15',
        review_date: '2027-12-15',
        rows: [{ date: '2026-12-15', r: 1, source: 'forward' }],
      }),
    }
  }
  try {
    assert.equal(await loadTrendR({ version: 'v-test', trend_display: false }), null)
    assert.equal(await loadTrendR({ version: 'v-test' }), null)
    assert.equal(called, 0)

    const on = await loadTrendR({ version: 'v-test', trend_display: true })
    assert.equal(called, 1)
    assert.equal(on.degraded, false)
    assert.equal(on.rows.length, 1)
  } finally {
    globalThis.fetch = prevFetch
  }
})

test('开关关闭时今日页、历史页、说明页三处同步隐藏（即使内存/缓存有旧 trendR）', async () => {
  const d = makeFixture({ trendDisplay: false })
  const todayHtml = await render(Today, { d }, 'zh')
  const historyHtml = await render(History, { d }, 'zh')
  const aboutHtml = await render(About, { d }, 'zh')
  assert.ok(!todayHtml.includes('data-role="trend-r-panel"'))
  assert.ok(!historyHtml.includes('data-role="trend-r-col"'))
  assert.ok(!aboutHtml.includes('data-role="trend-r-about"'))
})

test('红灯灭且 R=1、红灯亮且 R=0 独立显示互不覆盖，R 缺失与降级显示数据不足', async () => {
  const offAndR1 = await render(Today, { d: makeFixture({ trendDisplay: true, redDisplay: 0, rVal: 1 }) }, 'zh')
  assert.ok(offAndR1.includes('长期趋势：下行条件成立'))
  assert.ok(offAndR1.includes('试运行指标｜独立验证结果不可评'))
  assert.ok(offAndR1.includes('2027-12 复盘。'))
  assert.ok(!offAndR1.includes('data-role="red-badge"'))

  const onAndR0 = await render(Today, { d: makeFixture({ trendDisplay: true, redDisplay: 1, rVal: 0 }) }, 'zh')
  assert.ok(onAndR0.includes('data-role="red-badge"'))
  assert.ok(onAndR0.includes('长期趋势：下行条件未成立'))

  const rNull = await render(Today, { d: makeFixture({ trendDisplay: true, redDisplay: 0, rVal: null }) }, 'zh')
  assert.ok(rNull.includes('长期趋势：数据不足，无法判断'))

  const rDeg = await render(Today, { d: makeFixture({ trendDisplay: true, redDisplay: 0, rVal: 1, degraded: true }) }, 'zh')
  assert.ok(rDeg.includes('长期趋势：数据不足，无法判断'))
  assert.ok(rDeg.includes('2027-12 复盘。'))

  // N05：降级且无法确认复盘年月时，今日页与说明页同步隐藏整行
  const noRevFixture = makeFixture({ trendDisplay: true, redDisplay: 0, rVal: 1, degraded: true })
  noRevFixture.trendR.review_date = null
  assert.ok(!(await render(Today, { d: noRevFixture }, 'zh')).includes('data-role="trend-r-panel"'))
  assert.ok(!(await render(About, { d: noRevFixture }, 'zh')).includes('data-role="trend-r-about"'))
})

test('N03/N05：loadTrendR 严格校验版本、真实日历日、来源边界、复盘日、cache:no-cache 与请求超时', async () => {
  const build = { version: 'v-cur', trend_display: true }
  const cases = [
    { name: '旧版本', doc: { schema: 'mw-trend-r/1', version: 'v-old', degraded: false, effective_date: '2026-12-13', review_date: '2027-12-13', rows: [{ date: '2026-12-13', r: 1, source: 'forward' }] } },
    { name: '空行 rows:[null]', doc: { schema: 'mw-trend-r/1', version: 'v-cur', degraded: false, effective_date: '2026-12-13', review_date: '2027-12-13', rows: [null] } },
    { name: '重复日期', doc: { schema: 'mw-trend-r/1', version: 'v-cur', degraded: false, effective_date: '2026-12-13', review_date: '2027-12-13', rows: [{ date: '2026-12-13', r: 1, source: 'forward' }, { date: '2026-12-13', r: 0, source: 'forward' }] } },
    { name: '非法来源枚举', doc: { schema: 'mw-trend-r/1', version: 'v-cur', degraded: false, effective_date: '2026-12-13', review_date: '2027-12-13', rows: [{ date: '2026-12-13', r: 1, source: 'unknown' }] } },
    { name: '非法 r 类型（布尔）', doc: { schema: 'mw-trend-r/1', version: 'v-cur', degraded: false, effective_date: '2026-12-13', review_date: '2027-12-13', rows: [{ date: '2026-12-13', r: true, source: 'forward' }] } },
    { name: '非真实日历日 2026-99-99', doc: { schema: 'mw-trend-r/1', version: 'v-cur', degraded: false, effective_date: '2026-12-13', review_date: '2027-12-13', rows: [{ date: '2026-99-99', r: 1, source: 'forward' }] } },
    { name: '平年闰日 2026-02-29', doc: { schema: 'mw-trend-r/1', version: 'v-cur', degraded: false, effective_date: '2026-12-13', review_date: '2027-12-13', rows: [{ date: '2026-02-29', r: 1, source: 'backfill' }] } },
    { name: '生效日当天标 backfill', doc: { schema: 'mw-trend-r/1', version: 'v-cur', degraded: false, effective_date: '2026-12-13', review_date: '2027-12-13', rows: [{ date: '2026-12-13', r: 1, source: 'backfill' }] } },
    { name: '生效日前标 forward', doc: { schema: 'mw-trend-r/1', version: 'v-cur', degraded: false, effective_date: '2026-12-13', review_date: '2027-12-13', rows: [{ date: '2026-12-12', r: 1, source: 'forward' }] } },
    { name: '正常非降级缺 review_date', doc: { schema: 'mw-trend-r/1', version: 'v-cur', degraded: false, effective_date: '2026-12-13', review_date: null, rows: [{ date: '2026-12-13', r: 1, source: 'forward' }] } },
  ]
  const origFetch = globalThis.fetch
  let seenCache = null
  try {
    for (const c of cases) {
      globalThis.fetch = async (_url, opts) => {
        seenCache = opts?.cache
        return { ok: true, json: async () => c.doc }
      }
      const res = await loadTrendR(build, '1')
      assert.equal(seenCache, 'no-cache', 'PM 裁定：R 请求须用 cache: no-cache')
      assert.equal(res.degraded, true, `${c.name} 应降级`)
      assert.deepEqual(res.rows, [], `${c.name} 不得透传异常行`)
    }
    // 独立超时保护
    globalThis.fetch = (_url, opts) => new Promise((_resolve, reject) => {
      opts?.signal?.addEventListener('abort', () => reject(new Error('aborted')))
    })
    const t0 = Date.now()
    const timedOut = await loadTrendR(build, '2', 30)
    assert.equal(timedOut.degraded, true)
    assert.deepEqual(timedOut.rows, [])
    assert.ok(Date.now() - t0 < 1000)
  } finally {
    globalThis.fetch = origFetch
  }
  // 即使外部直接传入含 null 行的对象，Today / History 渲染也不崩溃
  const broken = makeFixture({ trendDisplay: true, redDisplay: 0, rVal: 1 })
  broken.trendR.rows = [null, { date: broken.latest.date, r: 1, source: 'forward' }]
  assert.ok((await render(Today, { d: broken }, 'zh')).includes('长期趋势：下行条件成立'))
  assert.ok((await render(History, { d: broken }, 'zh')).includes('下行条件成立'))
})

test('历史页明细表增加试运行列、backfill 标回算、图上不加 R 底色；说明页含定义与标注', async () => {
  const d = makeFixture({ trendDisplay: true, redDisplay: 0, rVal: 1 })
  const historyHtml = await render(History, { d }, 'zh')
  assert.ok(historyHtml.includes('长期趋势（试运行）'))
  assert.ok(historyHtml.includes('回算'))
  assert.ok(historyHtml.includes('下行条件成立'))
  // 图表不包含任何 trend_r 序列或底色
  const histSrc = readFileSync(new URL('../src/pages/History.vue', import.meta.url), 'utf8')
  // 图表配置移到 chart.js，History.vue 里从整理图上数据到脚本末尾一段一并核对。
  const chartBlock = histSrc.slice(histSrc.indexOf('const chartData = computed('), histSrc.indexOf('</script>')) +
    readFileSync(new URL('../src/chart.js', import.meta.url), 'utf8')
  assert.ok(histSrc.includes('const chartData = computed(') && chartBlock.length > 500 && !chartBlock.includes('trendR') && !chartBlock.includes('trend_r'))

  const aboutHtml = await render(About, { d }, 'zh')
  assert.ok(aboutHtml.includes('data-role="trend-r-about"'))
  assert.ok(aboutHtml.includes('试运行指标｜独立验证结果不可评'))
  assert.ok(aboutHtml.includes('200 日均线'))
})

test('四种语言均完整渲染常驻标注且不被折叠，样式允许窄屏换行不截断', async () => {
  const d = makeFixture({ trendDisplay: true, redDisplay: 0, rVal: 1 })
  for (const lang of ['zh', 'en', 'fr', 'ja']) {
    const html = await render(Today, { d }, lang)
    assert.ok(html.includes(messages[lang].trendR.badge), `${lang} 缺少常驻标注`)
    assert.ok(html.includes(messages[lang].trendR.disclaimer), `${lang} 缺少免责说明`)
    // 常驻标注不在 <details> 内
    const detailsIdx = html.indexOf('<details')
    const badgeIdx = html.indexOf('data-role="trend-r-badge"')
    assert.ok(badgeIdx > 0 && (detailsIdx < 0 || badgeIdx < detailsIdx))
  }
  const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8')
  assert.ok(css.includes('.trend-r-badge') && css.includes('overflow-wrap: anywhere'))
  // N05：校验四种语言精确的“不可评”标注与日文来源译名
  assert.equal(messages.zh.trendR.badge, '试运行指标｜独立验证结果不可评')
  assert.equal(messages.en.trendR.badge, 'Trial indicator — Independent validation could not be assessed')
  assert.equal(messages.fr.trendR.badge, 'Indicateur à l’essai — Résultat de la validation indépendante non évaluable')
  assert.equal(messages.ja.trendR.badge, '試行指標｜独立検証は評価不可')
  assert.equal(messages.ja.trendR.source.forward, '運用開始後の記録')
})
