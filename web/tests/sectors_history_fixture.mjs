// T04 附注 D 测试共用夹具（合成的 mw-sectors-history/1，不是生产数据）
export const UNITS = ['SPY', 'QQQ', 'IWM', 'SMH', 'XLK', 'XLF', 'XLE', 'XLV', 'XLI', 'XLY', 'XLP', 'XLU', 'XLB']
export function rows(n, k = 0) {
  return Array.from({ length: n }, (_, i) => ({ date: new Date(Date.UTC(2026, 7, 1 + i)).toISOString().slice(0, 10),
    close: 100 + k + i, temp: ((i + k) % 9) - 4 }))
}
export function fixture(latest = 'a'.repeat(64)) {
  return { schema: 'mw-sectors-history/1', available: true, as_of: '2026-09-29', source_sha256: 'b'.repeat(64),
    latest_sha256: latest, units: Object.fromEntries(UNITS.map((u, k) => [u, rows(60, k)])) }
}

