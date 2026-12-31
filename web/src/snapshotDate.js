// 仅校验快照已有记录日，不读取当前时间，不补造日期。
export function snapshotDate(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith('0000-')) return '缺失'
  const date = new Date(`${value}T00:00:00Z`)
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value ? value : '缺失'
}
export function comparisonDateNote(rows) {
  if (rows.length < 2) return ''
  const dates = rows.map(row => snapshotDate(row.date))
  if (dates.includes('缺失')) return '记录日缺失，以下仅列示各自快照，不作同期比较'
  return new Set(dates).size > 1 ? '记录日不同，以下仅列示各自快照，不作同期比较' : ''
}
