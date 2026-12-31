// 独立回算契约，不能回退到正式前瞻数据。
export const REPLAY_NOTICE = '历史回算：按既定规则对过去数据计算，不是当时实时发布的前瞻记录，不作为预测能力或投资建议的证明；不进入正式前瞻评价。'
export const REPLAY_KEYS = ['date', 'spx_close', 'W', 'W3', 'S1', 'L1', 'L2', 'L3', 'L4', 'L5', 'PU',
  'n_lit', 'n_available', 'mr_A', 'mr_B', 'SM1_state', 'SM1_event', 'SM2_state', 'SM2_event', 'SM3_state', 'SM3_event', 'SM4_state', 'SM4_event']
const topKeys = ['schema', 'kind', 'archive_id', 'source_history_sha256', 'source_generated_at_et', 'start_date', 'end_date', 'n_rows', 'rows']
const object = (x) => x !== null && typeof x === 'object' && !Array.isArray(x)
const exactKeys = (x, keys) => object(x) && Object.keys(x).length === keys.length && keys.every((k) => Object.hasOwn(x, k))
function validDate(s) {
  if (typeof s !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(s)) return false
  const [y, m, d] = s.split('-').map(Number)
  const leap = y % 4 === 0 && (y % 100 !== 0 || y % 400 === 0)
  return y >= 1 && m >= 1 && m <= 12 && d >= 1 && d <= [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
}
export function validateReplay(value) {
  const fail = () => { throw new Error('历史回算归档不合规，请刷新页面或联系维护者') }
  if (!exactKeys(value, topKeys) || value.schema !== 'mw-historical-replay/1' || value.kind !== 'historical_replay' ||
    value.archive_id !== 'historical-replay-20261030-v2' || value.source_history_sha256 !== '2282816ae150913235c387d2c5ce890a7a8f416c5916d2e0a1e875677094224e' ||
    value.source_generated_at_et !== '2026-11-03T00:55:37-05:00' || value.start_date !== '2024-01-02' || value.end_date !== '2026-10-30' ||
    value.n_rows !== 711 || !Array.isArray(value.rows) || value.rows.length !== 711) fail()
  let previous = ''
  for (const r of value.rows) {
    if (!exactKeys(r, REPLAY_KEYS) || !validDate(r.date) || r.date <= previous) fail()
    previous = r.date
    for (const key of REPLAY_KEYS) {
      const x = r[key]
      if (key === 'date' || x === null) continue
      if (key.endsWith('_event')) { if (!['', 'open', 'close'].includes(x)) fail() }
      else if (key === 'spx_close') { if (typeof x !== 'number' || !Number.isFinite(x) || x <= 0) fail() }
      else if (['n_lit', 'n_available'].includes(key)) { if (!Number.isInteger(x) || x < 0 || x > 5) fail() }
      else if (['mr_A', 'mr_B'].includes(key)) { if (!Number.isSafeInteger(x)) fail() }
      else if (x !== 0 && x !== 1) fail()
    }
    if (r.n_lit !== null && r.n_available !== null && r.n_lit > r.n_available) fail()
  }
  if (value.rows[0].date !== value.start_date || previous !== value.end_date) fail()
  return value
}
export async function loadReplay(url, { signal, fetcher = globalThis.fetch } = {}) {
  const response = await fetcher(url, { signal, cache: 'no-store' })
  if (!response.ok) throw new Error('历史回算暂不可用，请重试或刷新页面')
  return validateReplay(await response.json())
}
