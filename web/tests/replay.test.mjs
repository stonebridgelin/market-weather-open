import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { validateReplay, loadReplay } from '../src/replay.js'

// 附注 B v3 §4：页面只接受归档 v2 的固定身份（v1 身份常量已替换，旧→新见实现说明）
import { fixture, V2_ID } from './replay_fixture.mjs'
test('独立契约保留0与null，不改写输入', () => {
  const value = fixture(), before = structuredClone(value)
  assert.equal(validateReplay(value), value)
  assert.deepEqual(value, before)
  assert.equal(value.rows[0].W, 0); assert.equal(value.rows[0].L5, null)
})
const bad = [
  ['错误契约', x => { x.schema = 't03-contract-1' }], ['额外T0', x => { x.T0 = '2026-11-02' }],
  ['伪存证', x => { x.rows[0].payload_hash = 'demo' }], ['少行', x => x.rows.pop()],
  ['重复日期', x => { x.rows[1].date = x.rows[0].date }], ['逆序', x => x.rows.reverse()],
  ['非法闰日', x => { x.rows[0].date = '2023-02-29' }], ['非标准日期', x => { x.rows[0].date = '2024-1-02' }],
  ['零年', x => { x.rows[0].date = '0000-01-02' }], ['错误范围', x => { x.end_date = '2026-10-29' }],
  ['旧v1截止', x => { x.end_date = '2026-10-26'; x.rows.splice(707) ; x.n_rows = 707 }], ['旧v1身份', x => { x.archive_id = 'historical-replay-20261028-v1' }],
  ['旧v1源SHA', x => { x.source_history_sha256 = '6bfbc59e8057839d19adf985b4b7e05b5b5d98aee8cea46891fd47eed01c2ea3' }],
  ['旧v1生成时间', x => { x.source_generated_at_et = '2026-10-28T02:34:34-04:00' }], ['越界11-02', x => { x.rows.push({ ...x.rows[710], date: '2026-11-02' }) }],
  ...[['W', false], ['W', 2], ['SM1_event', 'keep'], ['spx_close', NaN], ['spx_close', Infinity],
    ['spx_close', '100'], ['spx_close', 0], ['n_lit', 5], ['n_available', true], ['mr_A', 1.5]].map(([k, v]) => [k + ':' + String(v), x => { x.rows[0][k] = v }]),
]
for (const [name, edit] of bad) test('拒绝' + name, () => { const value = fixture(); edit(value); assert.throws(() => validateReplay(value)) })
test('只请求编译归档URL并传递abort，不回退到正式历史', async () => {
  const calls = [], controller = new AbortController()
  const got = await loadReplay('/assets/replay.json', { signal: controller.signal, fetcher: async (...a) => { calls.push(a); return { ok: true, json: async () => fixture() } } })
  assert.equal(got.rows.length, 711)
  assert.deepEqual(calls, [['/assets/replay.json', { signal: controller.signal, cache: 'no-store' }]])
})
test('HTTP失败、JSON失败和错误契约均拒绝', async () => {
  for (const response of [{ ok: false }, { ok: true, json: async () => { throw Error('bad json') } }, { ok: true, json: async () => ({ rows: [] }) }]) {
    let count = 0
    await assert.rejects(loadReplay('archive', { fetcher: async () => { count++; return response } }))
    assert.equal(count, 1)
  }
})
