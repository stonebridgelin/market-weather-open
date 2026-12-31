// 公开显示文件的版本、哈希、重试与字段契约。
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
const src = file => new URL('../src/' + file, import.meta.url)

const NOT_COMPUTED = { status: 'not_computed', phase: null, reason: 'not_computed', reason_text: '尚未计算', w_prime: null, g2: null, a_prime: null, n_prime: null, tier: 'missing' }
const row = (date, kw = {}) => ({ date, is_backfill: false, W: 1, W3: 1, S1: 1, L1: 1, L2: 0, L3: 1, L4: 1, L5: null, n_lit: 3, n_available: 4, spx_close: 6800.5,
  mr_A: 2, mr_B: 1, PU: 1, PU_B: 1, mr_status: 'ok', mr_A_status: 'ok', mr_B_status: 'ok', obs_spx: date, obs_vix: date, obs_oas: '2026-11-12',
  clock_start: 'ok', clock_freeze: 'ok', SM1_state: 1, SM2_state: 1, SM3_state: 0, SM4_state: 1, SM1_counter: 2, SM2_counter: 0, SM3_counter: 0, SM4_counter: 1,
  SM1_event: '', SM2_event: 'open', SM3_event: 'close', SM4_event: '', SM4_angles: ['1', '0', '-', '1', '0'], SM4_n_available: 4, SM4_n_good: 2, on_time_local: true,
  chain_line: 9, payload_hash: 'a'.repeat(64), ledger_pending: false, receipts: [], links: { payload: 'p', day_list: 'd', tsa: 't', clock: 'c' }, ...kw })
const wpRow = (date, w, g, kw = {}) => ({ date, status: 'computed', phase: 'live', reason: null, reason_text: null, w_prime: w, g2: g, a_prime: w === null ? 3 : 4, n_prime: w === null ? null : w ? 2 : 0, tier: tierOf(w, g), commit: 'c'.repeat(64), ...kw })
const tierOf = (w, g) => ({ '1,1': 'red', '1,0': 'red', '1,null': 'red', '0,1': 'yellow', '0,0': 'none', '0,null': 'missing', 'null,1': 'yellow_red_unknown', 'null,0': 'missing', 'null,null': 'missing' })[`${w},${g}`]
const btRows = ['2026-11-06', '2026-11-09', '2026-11-10', '2026-11-11'].map((date, i) => ({ date, w_prime: [1, 0, null, 0][i], g2: [0, 1, 1, 0][i], a_prime: [4, 4, 3, 4][i], n_prime: [2, 1, null, 0][i], tier: ['red', 'yellow', 'yellow_red_unknown', 'none'][i], source: 'backtest', spx_close: [6701, 6702.5, 6703.25, null][i] }))
const display = (rows, kw = {}) => ({ schema: 'mw-wprime-display/2', version: 'v1', switch_record_date: '2026-11-13', launch_date: '2026-11-12', backtest_start: '2026-11-06', backtest_end: '2026-11-11', backtest_rows: btRows, rows, ...kw })
const latestWp = r => Object.fromEntries(Object.entries(r).filter(([k]) => k !== 'commit'))
const dataCode = readFileSync(src('data.js'), 'utf8').replace('import.meta.env.BASE_URL', "'/'")
const D = await import('data:text/javascript;base64,' + Buffer.from(dataCode).toString('base64'))
function files({ wp = true, disp, raw, lat, status = 200 } = {}) {
  const r = row('2026-11-13')
  const dsp = disp || display([wpRow('2026-11-12', 0, 0), wpRow('2026-11-13', 1, 1)])
  const bytes = raw || Buffer.from(JSON.stringify(dsp))
  const common = { contract: D.CONTRACT, version: 'v1' }
  const build = { ...common, latest_record_date: r.date, last_payload_hash: r.payload_hash, ...(wp ? { wprime_display_sha256: createHash('sha256').update(bytes).digest('hex') } : {}) }
  const latest = { ...common, row: r, roles: {}, ...(wp ? { wprime: lat || latestWp(dsp.rows.find(x => x.date === r.date) || {}) } : {}) }
  return { latest, history: { ...common, rows: [r] }, build, schema: { ...common, fields: Object.fromEntries(Object.entries(D.REQUIRED_FIELDS).map(([k, type]) => [k, { type }])) }, bytes, status }
}
function serve(batches) {
  const calls = []
  globalThis.fetch = async url => {
    calls.push(url)
    const name = url.split('/').at(-1).split('?')[0].replace('.json', '')
    const nonceTry = Number(url.split('-').at(-1))
    const f = batches[Math.min(nonceTry, batches.length - 1)]
    if (name === 'wprime_display') {
      return { ok: f.status === 200, status: f.status, arrayBuffer: async () => f.bytes.buffer.slice(f.bytes.byteOffset, f.bytes.byteOffset + f.bytes.length) }
    }
    return { ok: true, status: 200, json: async () => structuredClone(f[name]) }
  }
  return calls
}
const noWait = async () => {}

test('未切换：不请求显示文件，结果与原接口相同（无 wp）', async () => {
  const calls = serve([files({ wp: false })])
  const d = await D.loadAll(3, noWait)
  assert.equal(d.wp, undefined); assert.ok(!calls.some(u => u.includes('wprime_display')))
})

test('已切换：取显示文件并核对版本、SHA-256 与同日期行；not_computed 正例', async () => {
  serve([files()])
  const d = await D.loadAll(3, noWait)
  assert.equal(d.wp.latest.date, '2026-11-13'); assert.equal(d.wp.display.rows.length, 2)
  const dsp = display([wpRow('2026-11-12', 0, 0)])
  serve([files({ disp: dsp, lat: { ...NOT_COMPUTED, date: '2026-11-13' } })])
  const e = await D.loadAll(3, noWait)
  assert.deepEqual(e.wp.latest, { ...NOT_COMPUTED, date: '2026-11-13' })
})

const bad = {
  '版本混用': () => files({ disp: display([wpRow('2026-11-12', 0, 0), wpRow('2026-11-13', 1, 1)], { version: 'old' }) }),
  '旧缓存显示文件（SHA 不符）': () => { const f = files(); f.build.wprime_display_sha256 = '0'.repeat(64); return f },
  '显示文件 404': () => ({ ...files(), status: 404 }),
  '非法类型': () => { const raw = Buffer.from('{"schema": 1'); const f = files({ raw }); return f },
  '同日期行字段不同': () => { const f = files(); f.latest.wprime = { ...f.latest.wprime, tier: 'none' }; return f },
  'not_computed 却含该日期': () => files({ lat: { ...NOT_COMPUTED, date: '2026-11-13' } }),
  'not_computed 不是固定对象': () => files({ disp: display([wpRow('2026-11-12', 0, 0)]), lat: { ...NOT_COMPUTED, date: '2026-11-13', reason_text: '其他' } }),
  'backtest_end 不早于 launch_date': () => files({ disp: display([wpRow('2026-11-12', 0, 0), wpRow('2026-11-13', 1, 1)], { backtest_end: '2026-11-12' }) }),
  '回测末行不是 backtest_end': () => files({ disp: display([wpRow('2026-11-12', 0, 0), wpRow('2026-11-13', 1, 1)], { backtest_end: '2026-11-10' }) }),
  'rows 首行早于 launch_date': () => files({ disp: display([wpRow('2026-11-11', 0, 0), wpRow('2026-11-13', 1, 1)]) }),
}
for (const [name, mk] of Object.entries(bad)) {
  test(`一致版本负例：${name} → 重试 3 次后报错，不显示部分数据`, async () => {
    const calls = serve([mk()])
    await assert.rejects(D.loadAll(3, noWait), /数据文件不一致，未显示/)
    assert.equal(calls.filter(u => u.includes('build.json')).length, 3)
  })
}

test('先不一致、随后恢复 → 正常显示', async () => {
  serve([bad['版本混用'](), files()])
  const d = await D.loadAll(3, noWait)
  assert.equal(d.wp.display.version, 'v1')
})

const RB_SHA = 'd'.repeat(64)
const extRows = ['2026-11-10', '2026-11-11', '2026-11-12'].map((date, i) => ({ date, w_prime: 0, g2: [0, 1, 0][i], a_prime: 4, n_prime: 1, tier: ['none', 'yellow', 'none'][i], source: 'backtest', spx_close: [6750, null, 6760][i] }))
const display3 = (rows, kw = {}) => ({ schema: 'mw-wprime-display/3', version: 'v1', switch_record_date: '2026-11-10', launch_date: '2026-11-10', forward_start: '2026-11-13', display_rebase_sha256: RB_SHA, backtest_start: '2026-11-06', backtest_end: '2026-11-12', backtest_rows: [...btRows.slice(0, 2), ...extRows], rows, ...kw })
const files3 = (kw = {}, buildKw = { display_rebase_sha256: RB_SHA }) => { const f = files({ disp: display3([wpRow('2026-11-13', 1, 1)], kw) }); Object.assign(f.build, buildKw); return f }

test('/3：按 forward_start 为界通过一致版本核对', async () => {
  serve([files3()])
  const d = await D.loadAll(3, noWait)
  assert.equal(d.wp.display.schema, 'mw-wprime-display/3'); assert.equal(d.wp.display.forward_start, '2026-11-13')
})

const bad3 = {
  'build.json 缺 display_rebase_sha256': () => files3({}, {}),
  '两处 display_rebase_sha256 不等': () => files3({}, { display_rebase_sha256: 'e'.repeat(64) }),
  'backtest_end 不早于 forward_start': () => files3({ backtest_end: '2026-11-13' }),
  '回测末行不是 backtest_end': () => files3({ backtest_end: '2026-11-11' }),
  'rows 首行不是 forward_start': () => files3({ forward_start: '2026-11-12', backtest_end: '2026-11-11', backtest_rows: [...btRows.slice(0, 2), ...extRows.slice(0, 2)] }),
  '缺 forward_start': () => { const f = files({ disp: (() => { const x = display3([wpRow('2026-11-13', 1, 1)]); delete x.forward_start; return x })() }); f.build.display_rebase_sha256 = RB_SHA; return f },
  '/2 带 forward_start': () => files({ disp: display([wpRow('2026-11-12', 0, 0), wpRow('2026-11-13', 1, 1)], { forward_start: '2026-11-13' }) }),
  '/2 带 display_rebase_sha256': () => files({ disp: display([wpRow('2026-11-12', 0, 0), wpRow('2026-11-13', 1, 1)], { display_rebase_sha256: RB_SHA }) }),
  '/2 的 build.json 带 display_rebase_sha256': () => { const f = files(); f.build.display_rebase_sha256 = RB_SHA; return f },
  '未知 schema': () => files({ disp: display([wpRow('2026-11-12', 0, 0), wpRow('2026-11-13', 1, 1)], { schema: 'mw-wprime-display/5' }) }),
}
for (const [name, mk] of Object.entries(bad3)) {
  test(`/3 一致版本负例：${name}`, async () => {
    serve([mk()])
    await assert.rejects(D.loadAll(3, noWait), /数据文件不一致，未显示/)
  })
}

const decorate = (r, red, streak, tier) => ({ ...r, red_display: red, red_off_streak: streak, tier_display: tier })
const disp4 = (props = {}) => {
  const d = display3([decorate(wpRow('2026-11-13', 0, 0), 1, 1, 'red')])
  return { ...d, schema: 'mw-wprime-display/4', effective_date: '2026-12-12',
    backtest_rows: d.backtest_rows.map(r => decorate(r, r.w_prime, 0, r.tier)), ...props }
}
function files4(disp = disp4(), lat) {
  const f = files({ disp, lat })
  f.build.display_rebase_sha256 = RB_SHA
  return f
}
test('/4 原始 W′ 未亮时可维持展示红灯', async () => {
  serve([files4()])
  const { wp } = await D.loadAll(3, noWait)
  assert.equal(wp.display.effective_date, '2026-12-12')
  assert.deepEqual([wp.latest.w_prime, wp.latest.red_display, wp.latest.red_off_streak], [0, 1, 1])
})
for (const [name, f] of [
  ['生效日无效', () => files4(disp4({ effective_date: '2026-02-30' }))],
  ['缺显示层级', () => files4(disp4({ rows: [decorate(wpRow('2026-11-13', 0, 0), 1, 1, undefined)] }))],
  ['显示层级与公开 G2 矛盾', () => files4(disp4({ rows: [decorate(wpRow('2026-11-13', null, 1), null, 0, 'missing')] }))],
  ['最新字段与同日不符', () => files4(disp4(), { ...latestWp(disp4().rows[0]), red_off_streak: 2 })],
]) test(`/4 拒绝：${name}`, async () => {
  serve([f()])
  await assert.rejects(D.loadAll(3, noWait), /数据文件不一致，未显示/)
})
