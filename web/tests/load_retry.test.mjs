// 审计第一批 M08：主文件请求失败的重试（任务卡 docs/tasks/任务卡_审计第一批_V1.3.md M08）。
// 桩 fetch 按轮次（nonce 末尾的轮号）返回；wait 记录等待次数。期望值在本文件手工写出。
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createHash } from 'node:crypto'

const dataCode = readFileSync(new URL('../src/data.js', import.meta.url), 'utf8').replace('import.meta.env.BASE_URL', "'/'")
const D = await import('data:text/javascript;base64,' + Buffer.from(dataCode).toString('base64'))
const MAIN = ['latest', 'history', 'build', 'schema']

const row = { date: '2026-11-13', payload_hash: 'a'.repeat(64) }
function goodFiles({ wp = false, trend = false } = {}) {
  const fields = Object.fromEntries(Object.entries(D.REQUIRED_FIELDS).map(([k, type]) => [k, { type }]))
  const r = Object.fromEntries(Object.keys(fields).map(k => [k, null]))
  Object.assign(r, row)
  const common = { contract: D.CONTRACT, version: 'v1' }
  const wpRow = { date: r.date, status: 'computed', phase: 'live', reason: null, reason_text: null, w_prime: 0, g2: 0, a_prime: 4, n_prime: 0, tier: 'none', commit: 'c'.repeat(64) }
  const disp = { schema: 'mw-wprime-display/2', version: 'v1', switch_record_date: '2026-11-13', launch_date: '2026-11-12', backtest_start: '2026-11-06', backtest_end: '2026-11-11',
    backtest_rows: [{ date: '2026-11-11', w_prime: 0, g2: 0, a_prime: 4, n_prime: 0, tier: 'none', source: 'backtest', spx_close: null }], rows: [wpRow] }
  const bytes = Buffer.from(JSON.stringify(disp))
  const build = { ...common, latest_record_date: r.date, last_payload_hash: r.payload_hash, ...(trend ? { trend_display: true } : {}),
    ...(wp ? { wprime_display_sha256: createHash('sha256').update(bytes).digest('hex') } : {}) }
  const latestWp = Object.fromEntries(Object.entries(wpRow).filter(([k]) => k !== 'commit'))
  return { latest: { ...common, row: r, roles: {}, ...(wp ? { wprime: latestWp } : {}) }, history: { ...common, rows: [r] }, build,
    schema: { ...common, fields }, display: bytes }
}

// plan(round, name) → 'ok' | 503 | 'nonjson' | 'reject:<消息>' | 'throw'
function serve(plan, files = goodFiles()) {
  const log = []
  globalThis.fetch = async (url) => {
    const name = url.split('/').at(-1).split('?')[0].replace('.json', '')
    const round = Number(url.split('-').at(-1))
    log.push({ round, name })
    const how = plan(round, name)
    if (how === 'throw') throw new Error('trend boom')
    if (typeof how === 'string' && how.startsWith('reject:')) throw new Error(how.slice(7))
    if (how === 503) return { ok: false, status: 503, json: async () => { throw new Error('no body') }, arrayBuffer: async () => new ArrayBuffer(0) }
    if (name === 'wprime_display') {
      const b = files.display
      return { ok: true, status: 200, arrayBuffer: async () => b.buffer.slice(b.byteOffset, b.byteOffset + b.length) }
    }
    if (how === 'nonjson') return { ok: true, status: 200, json: async () => JSON.parse('<html>502</html>') }
    if (name === 'trend_r') return { ok: true, status: 200, json: async () => { throw new Error('trend json boom') } }
    return { ok: true, status: 200, json: async () => structuredClone(files[name]) }
  }
  return log
}
function waits() {
  const w = []
  return { w, fn: async (ms) => { w.push(ms) } }
}
const mainOf = (log, round) => log.filter(x => x.round === round && MAIN.includes(x.name)).map(x => x.name).sort()

for (const bad of MAIN) {
  test(`主文件 ${bad} 第 1 轮 503、第 2 轮正常 → 成功；第 2 轮四个主文件都重新请求`, async () => {
    const log = serve((round, name) => (round === 0 && name === bad ? 503 : 'ok'))
    const { w, fn } = waits()
    const d = await D.loadAll(3, fn)
    assert.equal(d.latest.date, '2026-11-13')
    assert.deepEqual(mainOf(log, 1), [...MAIN].sort())
    assert.deepEqual(w, [1500])
  })
}

for (const bad of MAIN) {
  test(`主文件 ${bad} 第 1 轮返回非 JSON、第 2 轮正常 → 成功`, async () => {
    serve((round, name) => (round === 0 && name === bad ? 'nonjson' : 'ok'))
    const { w, fn } = waits()
    const d = await D.loadAll(3, fn)
    assert.equal(d.rows.length, 1)
    assert.deepEqual(w, [1500])
  })
}

test('3 轮都 503 → 拒绝；共 3 轮请求、2 次等待', async () => {
  const log = serve((round, name) => (name === 'latest' ? 503 : 'ok'))
  const { w, fn } = waits()
  await assert.rejects(D.loadAll(3, fn), (e) => e.message.includes('数据文件不一致，未显示') && e.message.includes('HTTP 503'))
  assert.deepEqual([...new Set(log.map(x => x.round))], [0, 1, 2])
  assert.deepEqual(w, [1500, 1500])
})

test('契约不兼容 → 第 1 轮后即拒绝，不再请求、0 次等待', async () => {
  const files = goodFiles()
  files.schema.contract = 'other-contract'
  const log = serve(() => 'ok', files)
  const { w, fn } = waits()
  await assert.rejects(D.loadAll(3, fn), /数据文件不一致，未显示：schema\.json 的数据契约 other-contract 与页面/)
  assert.deepEqual([...new Set(log.map(x => x.round))], [0])
  assert.deepEqual(w, [])
})

test('schema 字段不兼容 → 第 1 轮后即拒绝、0 次等待', async () => {
  const files = goodFiles()
  delete files.schema.fields.W
  const log = serve(() => 'ok', files)
  const { w, fn } = waits()
  await assert.rejects(D.loadAll(3, fn), /schema\.json 字段定义与页面不兼容/)
  assert.deepEqual([...new Set(log.map(x => x.round))], [0])
  assert.deepEqual(w, [])
})

test('异常消息恰含"不兼容"字样的网络错误 → 仍按可重试处理', async () => {
  const log = serve((round, name) => (round === 0 && name === 'build' ? 'reject:网络层报告：与代理不兼容' : 'ok'))
  const { w, fn } = waits()
  const d = await D.loadAll(3, fn)
  assert.equal(d.build.version, 'v1')
  assert.deepEqual(mainOf(log, 1), [...MAIN].sort())
  assert.deepEqual(w, [1500])
})

test('版本不一致（返回的可重试原因）→ 重试', async () => {
  const bad = goodFiles()
  bad.history.version = 'v0'
  const good = goodFiles()
  let round0 = true
  globalThis.fetch = async (url) => {
    const name = url.split('/').at(-1).split('?')[0].replace('.json', '')
    const r = Number(url.split('-').at(-1))
    round0 = r === 0
    return { ok: true, status: 200, json: async () => structuredClone((round0 ? bad : good)[name]) }
  }
  const { w, fn } = waits()
  const d = await D.loadAll(3, fn)
  assert.equal(d.latest.date, '2026-11-13'); assert.deepEqual(w, [1500])
})

test('显示文件失败一次后恢复 → 成功（回归）', async () => {
  const files = goodFiles({ wp: true })
  const log = serve((round, name) => (round === 0 && name === 'wprime_display' ? 503 : 'ok'), files)
  const { w, fn } = waits()
  const d = await D.loadAll(3, fn)
  assert.equal(d.wp.latest.date, '2026-11-13')
  assert.deepEqual(mainOf(log, 1), [...MAIN].sort())
  assert.deepEqual(w, [1500])
})

test('loadTrendR 抛异常 → 主站成功、trendR 为降级对象、不触发重试', async () => {
  const files = goodFiles({ trend: true })
  const log = serve((round, name) => (name === 'trend_r' ? 'throw' : 'ok'), files)
  const { w, fn } = waits()
  const d = await D.loadAll(3, fn)
  assert.equal(d.trendR.degraded, true)
  assert.deepEqual(d.trendR.rows, [])
  assert.deepEqual([...new Set(log.map(x => x.round))], [0])
  assert.deepEqual(w, [])
})

test('loadTrendR 解析失败 → 同样降级、不重试', async () => {
  const files = goodFiles({ trend: true })
  const log = serve(() => 'ok', files)
  const { w, fn } = waits()
  const d = await D.loadAll(3, fn)
  assert.equal(d.trendR.degraded, true)
  assert.deepEqual([...new Set(log.map(x => x.round))], [0])
  assert.deepEqual(w, [])
})

// ── 扫描整改 S4：单个请求 15 秒上限。假时钟按到期顺序逐个触发，时刻与剩余计时器数量可直接断言。
const settle = async () => { for (let i = 0; i < 5; i++) await new Promise(setImmediate) }
function fakeClock(t) {
  const real = [globalThis.setTimeout, globalThis.clearTimeout]
  const timers = new Map()
  let now = 0, id = 0
  globalThis.setTimeout = (fn, ms = 0) => { timers.set(++id, { at: now + ms, fn }); return id }
  globalThis.clearTimeout = (key) => { timers.delete(key) }
  t.after(() => { [globalThis.setTimeout, globalThis.clearTimeout] = real })
  return {
    get now() { return now },
    get pending() { return timers.size },
    // 走到 until；期间到期的计时器按时刻触发。
    async to(until) {
      await settle()
      for (;;) {
        const next = [...timers].filter(([, x]) => x.at <= until).sort((a, b) => a[1].at - b[1].at || a[0] - b[0])[0]
        if (!next) break
        timers.delete(next[0])
        now = next[1].at
        next[1].fn()
        await settle()
      }
      now = until
    },
  }
}
const watched = (promise) => {
  const state = { done: false }
  promise.then((value) => Object.assign(state, { done: true, value }), (error) => Object.assign(state, { done: true, error }))
  return state
}
const never = () => new Promise(() => {})
const okJson = (body) => ({ ok: true, status: 200, json: async () => structuredClone(body) })

const optionalLoaders = [
  ['loadSectors', 'sectors.json', (v) => v.s === null && v.err.includes('sectors.json') && v.err.includes('超时')],
  ['loadStocks', 'stocks.json', (v) => v.s === null && v.err.includes('stocks.json') && v.err.includes('超时')],
  ['loadSectorHistory', 'sectors_history.json', (v) => v === null],
]
for (const [loader, file, failedWith] of optionalLoaders) {
  test(`S4 ${loader} 无响应头 → 第 15 秒结束等待、中止请求；迟到结果不改写`, async t => {
    const clock = fakeClock(t)
    let signal, release
    globalThis.fetch = (url, options) => {
      assert.ok(url.includes(`data/${file}?v=`))
      assert.equal(options.cache, 'no-store')
      signal = options.signal
      return new Promise((resolve) => { release = resolve }) // 故意忽略中止信号
    }
    const state = watched(D[loader]())
    await clock.to(14999)
    assert.equal(state.done, false)
    assert.equal(signal.aborted, false)
    await clock.to(15000)
    assert.equal(state.done, true)
    assert.equal(signal.aborted, true)
    assert.ok(failedWith(state.value), JSON.stringify(state.value))
    assert.equal(clock.pending, 0)
    const before = state.value
    release(okJson({ schema: 'mw-sectors/1', available: true }))
    await settle()
    assert.equal(state.value, before)
  })
}

for (const [method, start] of [
  ['json', () => D.loadSectors()],
  ['arrayBuffer', () => D.getDisplay('n-0')],
]) {
  test(`S4 第 14 秒收到响应头、${method}() 正文悬挂 → 第 15 秒超时，不重新计时`, async t => {
    const clock = fakeClock(t)
    let signal
    globalThis.fetch = (url, options) => {
      signal = options.signal
      return new Promise((resolve) => setTimeout(() => resolve({ ok: true, status: 200, [method]: never }), 14000))
    }
    const state = watched(start())
    await clock.to(14999)
    assert.equal(state.done, false)
    await clock.to(15000)
    assert.equal(state.done, true)
    assert.equal(signal.aborted, true)
    assert.match(state.error ? state.error.message : state.value.err, /超时/)
    assert.equal(clock.pending, 0)
  })
}

// plan(round, name) → 'hang' 或响应头到达的毫秒数
function serveTimed(plan, files = goodFiles()) {
  const log = []
  globalThis.fetch = (url, options) => {
    const name = url.split('/').at(-1).split('?')[0].replace('.json', '')
    const round = Number(url.split('-').at(-1))
    log.push({ round, name, signal: options.signal })
    const how = plan(round, name)
    if (how === 'hang') return never()
    const b = files.display
    const response = name === 'wprime_display'
      ? { ok: true, status: 200, arrayBuffer: async () => b.buffer.slice(b.byteOffset, b.byteOffset + b.length) }
      : okJson(files[name])
    return how ? new Promise((resolve) => setTimeout(() => resolve(response), how)) : Promise.resolve(response)
  }
  return log
}

for (const bad of MAIN) {
  test(`S4 主文件 ${bad} 悬挂 → 超时按可重试处理，第 2 轮成功`, async t => {
    const clock = fakeClock(t)
    const log = serveTimed((round, name) => (round === 0 && name === bad ? 'hang' : 0))
    const state = watched(D.loadAll())
    await clock.to(16499)
    assert.equal(log.filter((x) => x.round === 1).length, 0)
    assert.equal(log.find((x) => x.name === bad).signal.aborted, true)
    await clock.to(16500)
    assert.equal(state.done, true)
    assert.equal(state.value.latest.date, '2026-11-13')
    assert.equal(clock.pending, 0)
  })
}

test('S4 三轮全部超时 → 第 48 秒按现有失败提示拒绝，计时器全部清除', async t => {
  const clock = fakeClock(t)
  const log = serveTimed(() => 'hang')
  const state = watched(D.loadAll())
  await clock.to(47999)
  assert.equal(state.done, false)
  await clock.to(48000)
  assert.match(state.error.message, /数据文件不一致，未显示：读取 latest\.json 超时（15 秒）/)
  assert.equal(log.length, 12)
  assert.ok(log.every((x) => x.signal.aborted))
  assert.equal(clock.pending, 0)
})

test('S4 主文件每轮接近 15 秒返回、显示文件每轮悬挂 → 总等待不超过 93 秒', async t => {
  const clock = fakeClock(t)
  const log = serveTimed((round, name) => (name === 'wprime_display' ? 'hang' : 14999), goodFiles({ wp: true }))
  const state = watched(D.loadAll())
  await clock.to(92996)
  assert.equal(state.done, false)
  await clock.to(93000)
  assert.equal(state.done, true)
  assert.match(state.error.message, /读取 wprime_display\.json 超时/)
  assert.equal(log.filter((x) => x.name === 'wprime_display').length, 3)
  assert.equal(clock.pending, 0)
})

test('S4 补充 并行请求中一个提前失败 → 不等其余请求即进入下一轮，其余计时器到期后全部清除', async t => {
  const clock = fakeClock(t)
  const log = []
  globalThis.fetch = (url, options) => {
    const name = url.split('/').at(-1).split('?')[0].replace('.json', '')
    log.push({ name, signal: options.signal })
    return name === 'latest' ? Promise.resolve({ ok: false, status: 500 }) : never()
  }
  const state = watched(D.loadAll())
  await clock.to(3000)
  assert.equal(state.done, true)
  assert.match(state.error.message, /读取 latest\.json 失败（HTTP 500）/)
  assert.equal(log.length, 12)
  // 三轮各有三个请求仍在等待。
  assert.equal(clock.pending, 9)
  await clock.to(18000)
  assert.equal(clock.pending, 0)
  assert.ok(log.filter(x => x.name !== 'latest').every(x => x.signal.aborted))
})
