export const V2_ID = { archive_id: 'historical-replay-20261030-v2',
  source_history_sha256: '2282816ae150913235c387d2c5ce890a7a8f416c5916d2e0a1e875677094224e',
  source_generated_at_et: '2026-11-03T00:55:37-05:00', start_date: '2024-01-02', end_date: '2026-10-30', n_rows: 711 }
export function fixture() {
  const rows = Array.from({ length: 711 }, (_, i) => ({
    date: new Date(Date.UTC(2024, 0, 2 + i)).toISOString().slice(0, 10), spx_close: 100 + i,
    W: i === 1 ? 1 : 0, W3: 0, S1: 0, L1: 0, L2: 1, L3: 0, L4: 0, L5: null, PU: 1,
    n_lit: 1, n_available: 4, mr_A: 2, mr_B: null,
    SM1_state: 0, SM1_event: i === 2 ? 'close' : '', SM2_state: 0, SM2_event: '', SM3_state: 0, SM3_event: '', SM4_state: 0, SM4_event: '',
  }))
  ;['2026-10-26', '2026-10-27', '2026-10-28', '2026-10-29', '2026-10-30'].forEach((d, k) => { rows[706 + k].date = d })
  return { schema: 'mw-historical-replay/1', kind: 'historical_replay', ...V2_ID, rows }
}
