// S19 AI 分析页（任务卡 V1.5 第 9 节；A7、A11 的前端部分）。
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { build } from 'esbuild'
import { stubReka, createApp, modelRoot, walk, tick } from './vue_host.mjs'
import { parse, compileScript } from '@vue/compiler-sfc'
import { createSSRApp, h } from 'vue'
import { renderToString } from 'vue/server-renderer'

const require = createRequire(import.meta.url)
const root = fileURLToPath(new URL('../', import.meta.url))
const bundle = await build({
  absWorkingDir: root,
  stdin: { contents: `
    export { default as Ai } from './src/pages/Ai.vue'
    export { loadAi } from './src/data.js'
    export { optionalSession } from './src/optional.js'
    export { i18n, messages } from './src/i18n.js'
    export { default as aiMessages } from './src/locales/ai.json'
  `, resolveDir: root },
  bundle: true, platform: 'node', format: 'cjs', write: false,
  external: ['vue', 'vue-i18n'],
  define: { 'import.meta.env.BASE_URL': '"/market-weather-web/"' },
  plugins: [{ name: 'vue-test', setup(plugin) {
    stubReka(plugin)
    plugin.onLoad({ filter: /\.vue$/ }, ({ path }) => {
      const { descriptor, errors } = parse(readFileSync(path, 'utf8'), { filename: path })
      assert.deepEqual(errors, [])
      return { contents: compileScript(descriptor, { id: path, inlineTemplate: true }).content, loader: 'js' }
    })
  } }],
})
const mod = { exports: {} }
new Function('require', 'module', 'exports', bundle.outputFiles[0].text)(require, mod, mod.exports)
const { Ai, loadAi, optionalSession, i18n, messages, aiMessages } = mod.exports

const EVIL = '<img src=x onerror=alert(1)> /home/ Authorization'
const table = { columns: ['项目', '数值'], rows: [['标普 500', '6100.50']] }
function makeDay(date, extra = {}) {
  return {
    date, model: 'm', generated_at: `${date}T17:00:00-05:00`, one_line: `一句话 ${date}`, environment: '转差',
    risk_view: { level: '偏高', reasons: ['理由一'], wrong_if: ['看错条件'] },
    changes: [{ topic: '波动', direction: '改善', text: '变化文字' }],
    observations: [{ id: 'x-1', from_date: '2026-12-14', text: '留意旧事', result: '待人工', manual_result: '已发生', note: '备注', source_ids: ['S1'] }],
    drivers: [{ text: EVIL, source_ids: ['S1', 'S2'] }],
    web_quotes: [{ name: '原油', value: '70', change: '+1%', date, source_ids: ['S1'] }],
    watch: [{ id: 'y-1', text: '接下来的事', start_date: date, due_date: '2026-12-22' }],
    events: [{ date: '2026-12-22', time_et: '10:00', name: '数据发布', source_ids: ['S1'] }],
    sources: [{ id: 'S1', title: '来源甲', url: 'https://example.com/a' }, { id: 'S2', title: '坏链接', url: 'javascript:alert(1)' }],
    gaps: ['缺一项'], prev_ai: null, revised: false,
    system: { record_date: date, history: table, thresholds: table, note: '门槛说明', other: '其他变量', units: table, gaps: [] },
    ...extra,
  }
}
const payload = days => ({ schema: 'mw-ai/1', available: true, reason: null, days })
const prevAi = (date, previous = true) => ({ date, is_previous_session: previous, one_line: `旧结论 ${date}`, risk_view: { level: '中性' } })
const render = async (props, lang = 'zh') => {
  i18n.global.locale.value = lang
  return renderToString(createSSRApp({ render: () => h(Ai, props) }).use(i18n))
}
const d = date => ({ latest: { date } })

test('导航顺序与四语键集完整', () => {
  for (const lang of ['zh', 'en', 'fr', 'ja']) {
    assert.deepEqual(Object.keys(messages[lang].nav).slice(0, 7), ['today', 'history', 'sectors', 'stocks', 'ai', 'about', 'verify'])
  }
  const flat = (block, prefix = '') => Object.entries(block).flatMap(([k, v]) => typeof v === 'string' ? [[prefix + k, v]] : flat(v, `${prefix}${k}.`))
  const base = flat(aiMessages.zh).map(([k]) => k)
  for (const lang of ['en', 'fr', 'ja']) {
    assert.deepEqual(flat(aiMessages[lang]).map(([k]) => k), base)
    assert.ok(flat(aiMessages[lang]).every(([, v]) => v.trim()))
  }
  const app = readFileSync(root + 'src/App.vue', 'utf8')
  assert.match(app, /stocks: Stocks, ai: Ai, about: About/)
})

test('AI 数据只在本页读取；不兼容按错误处理，停用状态不出重试卡', async t => {
  const fetched = []
  const saved = globalThis.fetch
  t.after(() => { globalThis.fetch = saved })
  let body = payload([makeDay('2026-12-15')])
  globalThis.fetch = async url => { fetched.push(String(url)); return { ok: true, json: async () => body } }
  assert.equal((await loadAi()).s.days.length, 1)
  assert.match(fetched[0], /data\/ai\.json/)
  fetched.length = 0
  const session = optionalSession()
  session.enter('today')
  await tick()
  assert.equal(fetched.length, 0)
  body = { schema: 'mw-ai/1', available: false, reason: 'not_configured', days: [] }
  session.enter('ai', 'today')
  await tick()
  await tick()
  assert.equal(fetched.length, 1)
  assert.equal(session.failed('ai'), false)
  body = { schema: 'mw-ai/2', available: true, days: [] }
  assert.ok((await loadAi()).err)
  session.reset('ai')
  await tick()
  await tick()
  assert.equal(session.failed('ai'), true)
})

test('三种空状态与落后提示', async () => {
  const off = await render({ s: { available: false, reason: 'not_configured', days: [] }, d: d('2026-12-15') })
  assert.match(off, /AI 分析未启用或尚无结果/)
  const broken = await render({ s: { available: false, reason: 'read_error', days: [] }, d: d('2026-12-15') })
  assert.match(broken, /AI 分析暂时不可用/)
  const behind = await render({ s: payload([makeDay('2026-12-15')]), d: d('2026-12-16') })
  assert.match(behind, /最新交易日的分析尚未生成/)
  const current = await render({ s: payload([makeDay('2026-12-15')]), d: d('2026-12-15') })
  assert.doesNotMatch(current, /最新交易日的分析尚未生成/)
})

test('十个区块顺序、固定说明、上一次分析与更正提示、正文纯文本', async () => {
  const day = makeDay('2026-12-16', { prev_ai: prevAi('2026-12-14', false), revised: true })
  const html = await render({ s: payload([day]), d: d('2026-12-16') })
  const order = ['ai-summary', 'ai-compare', 'ai-today', 'ai-reasons', 'ai-changes', 'ai-observations', 'ai-watch', 'ai-quotes', 'ai-system', 'ai-sources']
    .map(role => html.indexOf(`data-role="${role}"`))
  assert.ok(order.every((at, i) => at >= 0 && (i === 0 || at > order[i - 1])), String(order))
  assert.match(html, /由 AI 生成，可能有错。AI 看法未经检验，不是正式预警。正式状态以今日页的红灯、黄灯为准。/)
  assert.match(html, /正式数据在分析之后有更正，以今日页和历史页为准。/)
  assert.match(html, /上一次分析（2026-12-14）/)
  assert.match(html, /上一交易日没有分析/)
  assert.match(html, /来自网上，未经系统核对/)
  assert.doesNotMatch(html, /<img/)
  assert.match(html, /&lt;img src=x/)
  assert.doesNotMatch(html, /href="javascript:/)
  for (const link of html.match(/<a [^>]*>/g)) assert.match(link, /rel="noopener noreferrer"/)
  const english = await render({ s: payload([day]), d: d('2026-12-16') }, 'en')
  assert.match(english, /in Chinese only/)
  assert.match(english, /Elevated/)
  assert.doesNotMatch(readFileSync(root + 'src/pages/Ai.vue', 'utf8'), /v-html/)
})

test('日期切换：对比左栏取该天自带的上一次分析', async t => {
  i18n.global.locale.value = 'zh'
  const days = [
    makeDay('2026-12-16', { prev_ai: prevAi('2026-12-15') }),
    makeDay('2026-12-15', { prev_ai: prevAi('2026-12-11', false) }),
  ]
  const host = modelRoot(t)
  const app = createApp({ render: () => h(Ai, { s: payload(days), d: d('2026-12-16') }) }).use(i18n)
  app.mount(host)
  t.after(() => app.unmount())
  const text = () => walk(host).map(n => n.tag === '!' ? '' : n.text).join(' ')
  const button = label => walk(host).find(n => n.tag === 'button' && walk(n).some(c => c.text === label))
  assert.match(text(), /旧结论 2026-12-15/)
  assert.equal(button('后一天').props.disabled, true)
  button('前一天').props.onClick()
  await tick()
  assert.match(text(), /一句话 2026-12-15/)
  assert.match(text(), /旧结论 2026-12-11/)
  assert.equal(button('前一天').props.disabled, true)
})

test('S20 T1/T4/T8：多语言译文切换、来源标记与系统表词表、缺条回退中文、旧数据兼容', async () => {
  const sysHistory = {
    columns: ['日期', 'SPX 收盘', '距 90 日高点', '红灯', '等待熄灭天数', 'W′', '黄灯', 'L1', 'L2', 'L3', '长期趋势 R'],
    rows: [['2026-12-16', '6100.50', '-0.5%', '0', '0', '0', '0', '0', '0', '0', '缺失']],
  }
  const sysThresholds = {
    columns: ['灯', '指标', '2026-12-15', '2026-12-16', '触发线', '今天状态', '与前一日相比'],
    rows: [
      ['L1', '收盘相对 200 日均线', '+5.00%', '+5.20%', '低于 0%', '灭', '远离触发'],
      ['L2', 'VIX（括号内为当日 80% 分位）', '缺失（18.50）', '15.20（18.50）', '高于分位值', '灭', '基本不变'],
    ],
  }
  const sysUnits = {
    columns: ['代码', '名称', '1 日', '22 日', '相对 50 日均线', '相对 200 日均线', '温度', '温度 5 日变化'],
    rows: [['SPY', '标普 500', '+1.0%', '+2.0%', '+1.5%', '+5.2%', '+1', '缺失']],
  }
  const day = makeDay('2026-12-16', {
    prev_ai: prevAi('2026-12-15', true),
    system: {
      record_date: '2026-12-16', history: sysHistory, thresholds: sysThresholds,
      note: '门槛说明保留中文', other: '其他变量保留中文', units: sysUnits, gaps: ['系统缺口保留中文'],
    },
    i18n: {
      en: {
        one_line: 'EN summary 6100.50 [系统]',
        'prev_ai.one_line': 'EN prev summary [上次总结]',
        'drivers[0].text': 'EN driver <img src=x> [网上]',
        'risk_view.reasons[0]': 'EN reason [系统]',
        // 故意缺少 risk_view.wrong_if[0]（模拟 T4 不合格被剔除，应显示中文）
        'changes[0].topic': 'Volatility',
        'changes[0].text': 'EN change [上次总结]',
        'observations[0].text': 'EN old watch',
        'observations[0].note': 'EN obs note [常识]',
        'watch[0].text': 'EN watch next [推测]',
        'events[0].name': 'EN data release',
        'web_quotes[0].name': 'Crude oil',
        'web_quotes[0].value': '$70',
        'web_quotes[0].change': '+1%',
        'gaps[0]': 'EN one gap',
      },
      fr: { one_line: 'Résumé FR [系统]' },
      ja: { one_line: '日本語要約 [系统]' },
    },
  })

  // T1 英文：译文、来源标记词表、系统表词表、翻译声明、系统提示与来源标题、纯文本转义
  const enHtml = await render({ s: payload([day]), d: d('2026-12-16') }, 'en')
  assert.match(enHtml, /EN summary 6100\.50 \[System\]/)
  assert.match(enHtml, /EN prev summary \[Previous\]/)
  assert.match(enHtml, /EN driver &lt;img src=x&gt; \[Web\]/)
  assert.doesNotMatch(enHtml, /<img/)
  assert.match(enHtml, /EN reason \[System\]/)
  assert.match(enHtml, /看错条件/) // T4 缺失译文回退中文
  assert.match(enHtml, /Volatility/)
  assert.match(enHtml, /EN obs note \[Background\]/)
  assert.match(enHtml, /EN watch next \[Speculation\]/)
  assert.match(enHtml, /Crude oil \$70.* \(\+1%\)/)
  assert.match(enHtml, /EN one gap/)
  assert.match(enHtml, /Machine-translated by Gemini\. The Chinese version is authoritative\./)
  assert.doesNotMatch(enHtml, /in Chinese only/)
  // 系统表固定词表（列名、指标名、状态、方向、缺失、单元名称）
  assert.match(enHtml, /SPX close/)
  assert.match(enHtml, /Close vs 200d MA/)
  assert.match(enHtml, /Farther from trigger/)
  assert.match(enHtml, /Missing \(18\.50\)/)
  assert.match(enHtml, /S&amp;P 500/)
  assert.doesNotMatch(enHtml, /保留中文/)
  assert.match(enHtml, /Translation unavailable/)
  assert.match(enHtml, /来源甲/)

  // T1 法文与日文切换
  const frHtml = await render({ s: payload([day]), d: d('2026-12-16') }, 'fr')
  assert.match(frHtml, /Résumé FR \[Système\]/)
  assert.match(frHtml, /Traduit automatiquement par Gemini/)
  assert.match(frHtml, /Clôture SPX/)

  const jaHtml = await render({ s: payload([day]), d: d('2026-12-16') }, 'ja')
  assert.match(jaHtml, /日本語要約/)
  assert.match(jaHtml, /Gemini による自動翻訳/)
  assert.match(jaHtml, /SPX 終値/)

  // 中文模式始终显示中文原文且不显示翻译说明
  const zhHtml = await render({ s: payload([day]), d: d('2026-12-16') }, 'zh')
  assert.match(zhHtml, /一句话 2026-12-16/)
  assert.doesNotMatch(zhHtml, /由 Gemini 自动翻译/)
  assert.doesNotMatch(zhHtml, /EN summary/)

  // T8 S19 旧数据没有 i18n：英文页面照常显示中文原文与“仅中文”说明
  const legacy = makeDay('2026-12-15')
  const legacyEn = await render({ s: payload([legacy]), d: d('2026-12-15') }, 'en')
  assert.match(legacyEn, /一句话 2026-12-15/)
  assert.match(legacyEn, /in Chinese only/)
  assert.doesNotMatch(legacyEn, /Machine-translated by Gemini/)
})

test('S21 12-29 已发布结构的系统句式、缺失及标记间距', async () => {
  const date = '2026-12-29'
  const empty = { columns: [], rows: [] }
  const day = makeDay(date, {
    risk_view: {level:'中性', reasons:[], wrong_if:[]}, drivers:[], changes:[], events:[], watch:[],
    observations:[], web_quotes:[], sources:[], gaps:[],
    i18n: Object.fromEntries(['fr','en','ja'].map(lang => [lang, {one_line:'Index[系统]rose[网上]today'}])),
    system: {history:empty, thresholds:empty, units:empty,
      note:'W′ 今天亮 1 盏，至少 2 盏才触发。红灯在等待熄灭：已连续 2 天未触发，再有 1 个交易日未触发即熄灭。',
      other:'SPX 1 日 +0.12%，5 日 缺失，20 日 -1.20%；相对 50 日均线 缺失；距 252 日高点 1.2%；VIX 缺失；高收益利差 3.12%（前一日所用 缺失）。',
      gaps:['行业数据为收盘后快版，温度当晚更新。','2026-12-29 VIX 缺失。','2026-12-29 标普收盘缺失。','行业数据缺失或两份行业文件不一致，行业全部写缺失。',
        '程序算出的 L1、G2 状态与正式灯不一致，以正式灯为准，该灯的离触发线写缺失。',
        '行业数据日期为 2026-12-28，与记录日 2026-12-29 不同；按精确日期取不到的写缺失。',
        '高收益利差观测日 2026-12-24，落后超过 1 个交易日，未采用过期报价。',
        'VIX 2026-12-01 早期历史与公开记录相差超过 0.02，采用公开记录值 21.50。']},
  })
  for (const lang of ['en','fr','ja']) {
    const html = await render({s:payload([day]),d:d(date)},lang)
    if (lang === 'en') assert.match(html,/1 light on.*At least 2/)
    assert.ok(html.includes({en:'Temperature updates later tonight',fr:'mise à jour ce soir',ja:'温度は当日夜に更新'}[lang]))
    assert.match(html,/21\.50/)
    assert.doesNotMatch(html,/3\.12%/)
    assert.doesNotMatch(html,/Translation unavailable|Traduction indisponible|翻訳がありません/)
    if (lang !== 'ja') {
      assert.doesNotMatch(html,/[\p{Script=Han}：（），；。]/u)
      assert.match(html,/Index \[.+?\] rose \[.+?\] today/)
    }
  }
  for (const oldDate of ['2026-12-29','2026-12-30']) {
    const thresholds = {columns:[], rows:[['G2','利差 20 日涨幅','8.7%','9.1%','≥7.5%','满足','基本不变']]}
    const oldDay = {...day, date:oldDate, system:{...day.system, thresholds}}
    for (const lang of ['zh','en','fr','ja']) {
      const html = await render({s:payload([oldDay]),d:d(oldDate)},lang)
      assert.ok(html.includes('G2') && html.includes(oldDate))
      assert.doesNotMatch(html, /3\.12%|8\.7%|9\.1%|7\.5%/)
    }
  }
  day.system.other = day.system.other.split('；高收益利差')[0] + '。'
  assert.match(await render({s:payload([day]),d:d(date)},'en'),/VIX: Missing/)
  for (const n of [0,2,3,4]) {
    day.system.note = 'W′ 今天亮 ' + n + ' 盏，至少 2 盏才触发。'
    assert.ok((await render({s:payload([day]),d:d(date)},'en')).includes(n + ' lights on'))
  }
  day.system.note = 'W′：缺失。'
  assert.match(await render({s:payload([day]),d:d(date)},'en'),/W′: Missing/)
})
