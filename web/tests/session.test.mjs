// 挂载真实 App，宿主只模拟节点和页面边界，所有请求经过真实加载器。
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { build } from 'esbuild'
import { parse, compileScript } from '@vue/compiler-sfc'
import { node, createApp, walk, tick, stubReka } from './vue_host.mjs'

const root = fileURLToPath(new URL('../', import.meta.url))
const bundle = await build({
  absWorkingDir: root, bundle: true, write: false, platform: 'node', format: 'cjs',
  external: ['vue','vue-i18n'], define: { 'import.meta.env.BASE_URL': '"/"' },
  stdin: { contents: `
    export { default as App } from './src/App.vue'
    export { i18n } from './src/i18n.js'
    export { REQUIRED_FIELDS } from './src/data.js'
  `, resolveDir: root },
  plugins: [{ name: 'mount', setup(plugin) {
    stubReka(plugin)
    plugin.onLoad({ filter: /\.vue$/ }, ({ path }) => {
      const source0 = readFileSync(path, 'utf8')
      if (path.includes('/pages/') || !source0.includes('<script')) return { contents: `
        import { h } from 'vue'
        export const __esModule = true
        export default { inheritAttrs:false, setup(_, {attrs}) {
          return () => h('output', JSON.stringify(attrs))
        }}` }
      const source = !path.endsWith('/App.vue') ? source0 : source0.replace('</script>', 'defineExpose({ reload })\n</script>').replace("import('./pages/About.vue')",
        "(globalThis.failChunk ? Promise.reject(new Error('chunk')) : import('./pages/About.vue'))")
      return { contents: compileScript(parse(source).descriptor, { id: path, inlineTemplate: true }).content }
    })
  } }],
})
const mod = { exports: {} }
new Function('require','module','exports',bundle.outputFiles[0].text)(createRequire(import.meta.url),mod,mod.exports)
const { App, i18n, REQUIRED_FIELDS } = mod.exports

const codes = 'SPY QQQ IWM SMH XLK XLF XLE XLV XLI XLY XLP XLU XLB'.split(' ')
const common = { version: 'v', contract: 't03-contract-1' }
const fields = Object.fromEntries(Object.entries(REQUIRED_FIELDS).map(([k,type]) => [k,{ type }]))
const files = {
  latest: { ...common, row: null }, history: { ...common, rows: [] },
  build: { ...common, latest_record_date: null, last_payload_hash: null }, schema: { ...common, fields },
  sectors: { schema:'mw-sectors/1', available:true, units:codes.map(unit => ({unit})), as_of:'2026-11-02', source_sha256:'a'.repeat(64) },
  sectors_history: { schema:'mw-sectors-history/1', available:true, units:Object.fromEntries(codes.map(k => [k,[]])),
    as_of:'2026-11-02', latest_sha256:'a'.repeat(64) },
  stocks: { schema:'mw-stocks/2', available:true, stocks:[] },
}
async function mount(t, start='today') {
  const tree = node('root'), calls = [], pending = []
  let hash, errors = 0, slow = false, badMain = false
  const description = {
    writes: [],
    setAttribute(name, value) {
      this.writes.push([name, value])
      this[name] = value
    },
  }
  globalThis.document = {
    documentElement: {},
    querySelector: key => key === 'meta[name="description"]' ? description : null,
  }
  globalThis.window = { addEventListener: (_,fn) => { hash = fn }, removeEventListener() {} }
  globalThis.location = { hash:'#/'+start }
  globalThis.fetch = async (url, opts) => {
    const name = url.split('/').pop().split('.')[0]
    calls.push({name,url,opts})
    if (name === 'sectors' && errors > 0) { --errors; return {ok:false,status:500} }
    if (name === 'sectors' && slow) return new Promise(resolve => pending.push(resolve))
    return { ok:true, json:async () => badMain && name === 'latest' ? {} : files[name] }
  }
  const app = createApp(App).use(i18n)
  app.config.errorHandler = e => { if (e.message !== 'chunk') throw e }
  const vm = app.mount(tree)
  t.after(() => { app.unmount(); globalThis.failChunk = false })
  await tick()
  const find = tag => walk(tree).find(n => n.tag === tag)
  // 页头有主题按钮，重试按钮按 <main> 内定位。
  const retryButton = () => walk(find('main')).find(n => n.tag === 'button')
  return { tree, calls, find, retryButton, pending, description, async reload() { await vm.reload(); await tick() }, count: key => calls.filter(x => x.name === key).length,
    page: () => JSON.parse(walk(find('main')).find(n => n.tag === 'output').text),
    async go(page) { location.hash = '#/'+page; hash(); await tick() },
    async retry() { retryButton().props.onClick(); await tick() },
    errors(n) { errors = n }, slow(on) { slow = on }, badMain(on) { badMain = on } }
}

test('M20 首页与普通导航不取可选数据，行业和个股含停用入口会话复用', async t => {
  const m = await mount(t)
  for (const page of ['history','about','verify']) await m.go(page)
  assert.deepEqual(m.calls.map(x => x.name), ['latest','history','build','schema'])
  for (const page of ['sectors','today','sectors','stocks','today','stocks/inactive']) await m.go(page)
  assert.equal(m.page().inactiveEntry, true)
  assert.deepEqual(m.calls.slice(4).map(x => x.name), ['sectors','sectors_history','stocks'])
  for (const {url,opts} of m.calls.slice(4)) {
    assert.match(url,/\.json\?v=\d+$/)
    assert.equal(opts.cache,'no-store')
  }
})

test('M20 单页失败可重复重试，切页迟到响应不串页、不覆盖新结果', async t => {
  const m = await mount(t)
  m.errors(2)
  await m.go('sectors')
  assert.match(m.page().err,/500/)
  await m.retry()
  assert.match(m.page().err,/500/)
  m.slow(true)
  await m.retry()
  await m.go('stocks')
  assert.equal(m.page().s.schema,'mw-stocks/2')
  m.slow(false)
  await m.go('sectors')
  assert.equal(m.page().s.schema,'mw-sectors/1')
  m.pending.shift()({ok:false,status:500})
  await tick()
  assert.equal(m.page().err,'')
  assert.equal(m.count('sectors'),4)
})

test('M20 全局刷新丢弃在途结果和成功缓存', async t => {
  const m = await mount(t)
  await m.go('stocks')
  m.slow(true)
  await m.go('sectors')
  // 用主请求不兼容触发全局重试入口。
  m.badMain(true)
  await m.go('today')
  await m.go('sectors')
  m.slow(false)
  const component = m.find('main')
  assert.ok(component)
  await m.reload()
  assert.equal(m.count('sectors_history'), 1)
  assert.equal(m.count('sectors'), 2)
  await m.go('stocks')
  await m.go('sectors')
  assert.equal(m.count('stocks'), 1)
  assert.equal(m.count('sectors'), 2)
  m.badMain(false)
  await m.retry()
  for (const resolve of m.pending) resolve({ok:false,status:500})
  await tick()
  assert.equal(m.page().err,'')
  assert.equal(m.count('sectors_history'), 2)
  await m.reload()
  assert.equal(m.count('sectors_history'), 3)
  await m.go('stocks')
  assert.equal(m.count('stocks'),2)
})

test('B20-C01 刷新期间先返回的旧行业数据不能与新版主数据混用', async t => {
  const m = await mount(t)
  m.slow(true)
  await m.go('sectors')
  assert.equal(m.pending.length, 1)
  m.slow(false)

  // 主文件延迟到新版本发布。若过早请求行业，则立即读到旧版。
  const originalFetch = globalThis.fetch
  let release
  const publishing = new Promise(resolve => { release = resolve })
  let published = false
  const requests = []
  globalThis.fetch = async (url, options) => {
    const name = url.split('/').pop().split('.')[0]
    if (['latest', 'history', 'build', 'schema'].includes(name)) {
      await publishing
      return { ok: true, json: async () => ({ ...files[name], version: 'new' }) }
    }
    if (name === 'sectors' || name === 'sectors_history') {
      requests.push([name, published])
      const as_of = published ? '2026-11-03' : '2026-11-02'
      return { ok: true, json: async () => ({ ...files[name], as_of }) }
    }
    return originalFetch(url, options)
  }
  const refreshing = m.reload()
  m.pending.shift()({ ok: true, json: async () => files.sectors })
  await tick()
  published = true
  release()
  await refreshing
  assert.equal(m.page().d.build.version, 'new')
  assert.equal(m.page().s.as_of, '2026-11-03')
  assert.equal(m.page().history.as_of, '2026-11-03')
  await m.go('today')
  await m.go('sectors')
  assert.equal(m.page().s.as_of, '2026-11-03')
  assert.deepEqual(requests, [['sectors', true], ['sectors_history', true]])
})

test('B20-C01 连续刷新只允许最新主数据成功后加载当时所在页', async t => {
  const m = await mount(t)
  const originalFetch = globalThis.fetch
  const pending = []
  globalThis.fetch = (url, options) => {
    if (url.includes('/latest.json')) return new Promise(resolve => pending.push(resolve))
    return originalFetch(url, options)
  }
  const first = m.reload()
  await m.go('sectors')
  const second = m.reload()
  await m.go('stocks/inactive')
  assert.equal(m.count('sectors'), 0)
  assert.equal(m.count('sectors_history'), 0)
  assert.equal(m.count('stocks'), 0)
  pending[1]({ ok: true, json: async () => files.latest })
  await second
  assert.equal(m.page().inactiveEntry, true)
  assert.equal(m.page().s.schema, 'mw-stocks/2')
  pending[0]({ ok: true, json: async () => files.latest })
  await first
  assert.equal(m.count('stocks'), 1)
  assert.equal(m.count('sectors'), 0)
})

test('M20 异步页面块加载失败仍有导航，点击重试恢复', async t => {
  const m = await mount(t)
  globalThis.failChunk = true
  await m.go('about')
  assert.ok(m.find('nav'))
  assert.equal(walk(m.retryButton()).filter(n => n.tag === '#').map(n => n.text).join('').trim(),'Retry')
  globalThis.failChunk = false
  await m.retry()
  assert.ok(m.find('output'))
  await m.go('today')
  assert.ok(m.find('output'))
})

test('M21 切换语言同步文档语言、标题和摘要', async t => {
  const packs = {}
  for (const lang of ['en', 'zh', 'fr', 'ja']) {
    const pack = JSON.parse(readFileSync(root + 'src/locales/' + lang + '.json', 'utf8'))
    assert.equal(typeof pack.description, 'string', lang + '.description')
    assert.ok(pack.description.trim(), lang + '.description 不能为空')
    packs[lang] = pack
  }
  i18n.global.locale.value = 'en'
  const m = await mount(t)
  assert.deepEqual(m.description.writes.at(-1), ['content', packs.en.description])
  assert.equal(m.description.content, packs.en.description)
  for (const value of ['fr','ja','zh','en']) {
    const before = m.description.writes.length
    walk(m.tree).find(n => n.props['data-stub'] === 'select').props['onUpdate:modelValue'](value)
    await tick()
    const pack = packs[value]
    assert.equal(document.documentElement.lang, value)
    assert.equal(document.title, pack.nav.today+' · '+pack.site)
    assert.ok(m.description.writes.length > before)
    assert.deepEqual(m.description.writes.at(-1), ['content', pack.description])
    assert.equal(m.description.content, pack.description)
  }
})

// ── 扫描整改 S4：行业快照与走势图错配后的恢复。期望请求数照任务卡 §3.1 的表手工写出。
const hashA = 'a'.repeat(64), hashB = 'b'.repeat(64)
async function recovery(t, served) {
  const m = await mount(t)
  const originalFetch = globalThis.fetch
  const log = []
  const current = { sectors: files.sectors, sectors_history: files.sectors_history, ...served }
  const held = []
  let hold = false
  globalThis.fetch = async (url, options) => {
    const name = url.split('/').pop().split('.')[0]
    if (!Object.hasOwn(current, name)) return originalFetch(url, options)
    log.push(name)
    const body = current[name]
    if (hold) return new Promise(resolve => held.push(() => resolve({ ok: true, json: async () => body })))
    return body ? { ok: true, json: async () => body } : { ok: false, status: 500 }
  }
  await m.go('sectors')
  const count = () => [log.filter(x => x === 'sectors').length, log.filter(x => x === 'sectors_history').length]
  const base = count()
  return { m, current, held, hold(on) { hold = on }, hasRetry: () => !!m.retryButton(),
    added: () => count().map((n, i) => n - base[i]) }
}
const snapshotB = { ...files.sectors, as_of: '2026-11-03', source_sha256: hashB }
const trendB = { ...files.sectors_history, as_of: '2026-11-03', latest_sha256: hashB }

for (const [label, served, expected] of [
  ['日期不同', { sectors_history: trendB }, [1, 1]],
  ['日期相同、哈希不同', { sectors_history: { ...files.sectors_history, latest_sha256: hashB } }, [1, 1]],
  ['仅走势图读取失败', { sectors_history: null }, [0, 1]],
  ['仅行业快照读取失败', { sectors: null }, [1, 0]],
]) {
  test(`S4 ${label} → 重试新增请求数 ${expected.join('/')}，取到新版后恢复`, async t => {
    const r = await recovery(t, served)
    assert.equal(r.hasRetry(), true)
    // 只有重取到的项换成 B；单项失败时另一项沿用页面上已有的 A。
    const latest = expected[0] && expected[1]
    r.current.sectors = latest ? snapshotB : files.sectors
    r.current.sectors_history = latest ? trendB : files.sectors_history
    await r.m.retry()
    assert.deepEqual(r.added(), expected)
    const { s, history } = r.m.page()
    assert.equal(s.as_of, latest ? '2026-11-03' : '2026-11-02')
    assert.equal(history.as_of, s.as_of)
    assert.equal(history.latest_sha256, s.source_sha256)
    assert.equal(r.hasRetry(), false)
  })
}

test('S4 两项有效且匹配 → 不新增请求', async t => {
  const r = await recovery(t, {})
  assert.equal(r.hasRetry(), false)
  await r.m.go('today')
  await r.m.go('sectors')
  assert.deepEqual(r.added(), [0, 0])
})

test('S4 重试后仍错配 → 保留重试按钮，不自动循环', async t => {
  const r = await recovery(t, { sectors_history: trendB })
  await r.m.retry()
  await tick()
  assert.deepEqual(r.added(), [1, 1])
  assert.equal(r.hasRetry(), true)
  assert.notEqual(r.m.page().history.latest_sha256, r.m.page().s.source_sha256)
})

test('S4 重试途中离页，迟到的旧响应不写入', async t => {
  const r = await recovery(t, { sectors_history: trendB })
  r.hold(true)
  await r.m.retry()
  assert.equal(r.held.length, 2)
  await r.m.go('today')
  r.hold(false)
  // 新一轮返回 C（11-04），迟到的旧响应带的是 11-02 快照与 11-03 走势图，三者可区分。
  const hashC = 'c'.repeat(64)
  r.current.sectors = { ...files.sectors, as_of: '2026-11-04', source_sha256: hashC }
  r.current.sectors_history = { ...files.sectors_history, as_of: '2026-11-04', latest_sha256: hashC }
  await r.m.go('sectors')
  for (const release of r.held) release()
  await tick()
  assert.equal(r.m.page().s.as_of, '2026-11-04')
  assert.equal(r.m.page().history.as_of, '2026-11-04')
})

test('S4 补充 快照可用但结构损坏 → 只重取快照', async t => {
  // 损坏的快照哈希也对不上走势图：结构不可用时不做比较。
  const r = await recovery(t, { sectors: { ...files.sectors, units: files.sectors.units.slice(1), source_sha256: hashB } })
  assert.equal(r.hasRetry(), true)
  r.current.sectors = files.sectors
  await r.m.retry()
  assert.deepEqual(r.added(), [1, 0])
  assert.equal(r.hasRetry(), false)
})

test('S4 补充 快照不可用 → 不重取走势图', async t => {
  const r = await recovery(t, { sectors: { ...files.sectors, available: false, reason: 'missing' } })
  r.current.sectors = files.sectors
  await r.m.retry()
  assert.deepEqual(r.added(), [1, 0])
})

test('S4 补充 双方哈希都缺 → 页面不显示走势图，两项一起重取', async t => {
  const noHash = ({ source_sha256, latest_sha256, ...rest }) => rest
  const r = await recovery(t, { sectors: noHash(files.sectors), sectors_history: noHash(files.sectors_history) })
  assert.equal(r.hasRetry(), true)
  await r.m.retry()
  assert.deepEqual(r.added(), [1, 1])
})

test('S4 四种语言都有外部指标日期说明', () => {
  const texts = ['zh', 'en', 'fr', 'ja'].map(lang =>
    JSON.parse(readFileSync(root + 'src/locales/' + lang + '.json', 'utf8')).market.externalNote)
  assert.equal(texts[0], '日期为取值对应的交易日。部分指标可能沿用此前数据。')
  assert.equal(new Set(texts).size, 4)
  assert.match(readFileSync(root + 'src/pages/Sectors.vue', 'utf8'), /t\('market\.externalNote'\)/)
})
