// 预期手工取自已签设计；共用百分比向量取既有合成fixture，不用生产函数生成预期。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { safePct, safeYesNo, temperatureCell, changeText, currentRows, reconcileSelection,
  addSelection, removeSelection, resolveDetail, datesDiffer, metricRows } from '../src/sector_analysis.js'
import { forecastView, summaryBar, SECTOR_UNITS } from '../src/sectors.js'

const row = (unit, extra = {}) => ({ unit, name: '合成中文名称', date: '2026-10-30', temp_score: 0, ...extra })
const frozen = (value) => Object.freeze(value.map(x => Object.freeze(x)))
test('新显示包装：拒绝非法类型/非有限值及比例放大溢出', () => {
  for (const value of [null, undefined, NaN, Infinity, -Infinity, '2', true, false, {}, [], 2n]) {
    assert.equal(safePct(value), '缺失')
    assert.deepEqual(temperatureCell(value), { text: '缺失', style: null })
    assert.equal(changeText(value), '缺失')
  }
  assert.equal(safePct(Number.MAX_VALUE), '缺失')
  assert.equal(safePct(0), '0.0%')
  assert.equal(safePct(.0125, true), '+1.2%')
  assert.equal(safeYesNo(false), '否'); assert.equal(safeYesNo(true), '是')
  for (const v of [0, 1, 'true', null, undefined, {}, NaN]) assert.equal(safeYesNo(v), '缺失')
})
test('温度范围与唯一变化格式，不给无效值色块', () => {
  for (const v of [-5, 5, 1.5]) assert.deepEqual(temperatureCell(v), { text: '缺失', style: null })
  for (let n = -4; n <= 4; n++) {
    assert.equal(temperatureCell(n).text, String(n)); assert.ok(temperatureCell(n).style.background)
  }
  for (const [value, text] of [[2, '+2'], [0, '0'], [-0, '0'], [-1, '-1'], [1.5, '缺失'], ['2', '缺失']]) assert.equal(changeText(value), text)
})
test('已审百分比共用向量保持一致', () => {
  const vectors = JSON.parse(readFileSync(new URL('../../web_build/tests/fixtures/pct1_vectors.json', import.meta.url)))
  let count = 0
  for (const list of Object.values(vectors).filter(Array.isArray)) for (const v of list) {
    assert.equal(safePct(v.x), v.s); count++
  }
  assert.ok(count > 20)
})
test('身份/顺序/重复/上限/删除/清空和非法代码；输入不可变', () => {
  const rows = frozen([row('XLK'), row('XLF'), row('XLE'), row('XLV')])
  const before = JSON.stringify(rows); let ids = []
  for (const id of ['XLK', 'XLF', 'XLE']) ids = addSelection(ids, id, rows).codes
  assert.deepEqual(ids, ['XLK', 'XLF', 'XLE'])
  assert.deepEqual(addSelection(ids, 'XLK', rows), { codes: ids, message: '' })
  assert.equal(addSelection(ids, 'XLV', rows).message, '最多对照3个对象')
  assert.deepEqual(addSelection(ids, 'BRK.B', rows).codes, ids)
  assert.deepEqual(removeSelection(ids, 'XLF'), ['XLK', 'XLE'])
  assert.deepEqual(reconcileSelection([], rows), [])
  assert.equal(resolveDetail('BRK.B', rows), null)
  assert.equal(JSON.stringify(rows), before)
})
test('刷新从新输入定位，删除/停更/不可用清除；表格筛选不改所选身份', () => {
  const old = [row('XLK'), row('XLF')]; const ids = ['XLK', 'XLF']
  const refreshed = [row('XLK', { temp_score: 3 }), row('XLF', { status: 'stale' })]
  assert.deepEqual(reconcileSelection(ids, refreshed), ['XLK'])
  assert.equal(resolveDetail('XLK', refreshed).temp_score, 3)
  assert.equal(resolveDetail('XLF', refreshed), null)
  assert.deepEqual(reconcileSelection(ids, refreshed, false), [])
  assert.deepEqual(currentRows(old, ids).map(x => x.unit), ids)
  const filteredTableRows = old.filter(x => x.unit === 'XLF')
  assert.equal(filteredTableRows.length, 1)
  assert.deepEqual(currentRows(old, ids).map(x => x.unit), ids)
  assert.deepEqual(reconcileSelection(ids, []), [])
})
test('日期不齐、字段顺序、值等于输入原值格式化，无close或新计算', () => {
  const a = row('XLK', { temp_change_5d: 2, above_ma50: false, pct_vs_ma50: .0125, ret_22d: -.02 })
  assert.equal(datesDiffer([a, row('XLF')]), false)
  assert.equal(datesDiffer([a, row('XLF', { date: '2026-10-29' })]), true)
  const metrics = metricRows(a)
  assert.deepEqual(metrics.map(x => x.key), ['temp_score','temp_change_5d','above_ma50','above_ma200','pct_vs_ma50','pct_vs_ma200','ret_22d','drawdown_252d'])
  assert.deepEqual(metrics.map(x => x.text), ['0','+2','否','缺失','+1.2%','缺失','-2.0%','缺失'])
  assert.equal(metrics[6].note, '各自近22个交易日；未核实共同起点')
})
test('原SPY资格门、九行业汇总不改变；无资格不输出vol20', () => {
  const s = { available: true, forecast: { status: 'candidate', date: '2026-10-30', level: '和风', vol_now_22d: .1, vol_normal_1y: .2, vol20_forecast: .3 },
    units: SECTOR_UNITS.map(x => row(x)), market: { sectors_above_ma200: 4, sectors_above_ma50: 6 } }
  assert.equal(forecastView(s).vol20, '30.0%')
  assert.equal(forecastView(s).candidate, true)
  s.forecast = { ...s.forecast, status: 'unavailable', reason: 'vix_missing_degraded' }
  assert.equal(forecastView(s).candidate, false)
  assert.equal(Object.hasOwn(forecastView(s), 'vol20'), false)
  assert.equal(summaryBar(s), '截至 2026-10-30，9 个行业中 4 个站上 200 日线、6 个站上 50 日线')
  assert.equal(forecastView({ available: false }), null)
})
