// T04 附注 D v3 第 3、5 节：走势图纯函数（色阶、涨跌换算、范围标注、视图、图表配置、排序、生命周期控制器）。
// 期望值在本文件独立写出（设计给定的色点、手算的涨跌），不用被测函数生成期望。
import test from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import {
  tempColor, priceChange, rangeLabel, historyView, rowOk, chartOption, modeSelected, sortedUnits, TrendController, loadHistory,
  HISTORY_UNITS, HISTORY_REASON_TEXT, PRICE_GRAY, TEMP_STOPS, FIXED_NOTE, LEGEND_TEXT,
} from '../src/components/sectorsHistory.js'
const require = createRequire(new URL('../package.json', import.meta.url))
const echarts = require('echarts')

import { UNITS, rows, fixture } from './sectors_history_fixture.mjs'
import { BAD_ROWS } from './sectors_history_bad_rows.mjs'

test('单元清单与生成器固定顺序一致', () => assert.deepEqual(HISTORY_UNITS, UNITS))

test('色阶：5 个色点精确、中间线性渐变、越界取端点、深色用白字', () => {
  assert.deepEqual(TEMP_STOPS, [[-4, '#185783'], [-2, '#a9dfff'], [0, '#f2f3f5'], [2, '#ffc080'], [4, '#bd5900']])
  assert.equal(tempColor(-4).bg, '#185783'); assert.equal(tempColor(-2).bg, '#a9dfff'); assert.equal(tempColor(0).bg, '#f2f3f5')
  assert.equal(tempColor(2).bg, '#ffc080'); assert.equal(tempColor(4).bg, '#bd5900')
  // −3 = (#185783 + #a9dfff) / 2 = (96.5, 155, 193) → 四舍五入 (97, 155, 193)
  assert.equal(tempColor(-3).bg, '#619bc1')
  assert.equal(tempColor(9).bg, '#bd5900'); assert.equal(tempColor(-9).bg, '#185783')
  assert.equal(tempColor(-4).fg, '#ffffff'); assert.equal(tempColor(4).fg, '#ffffff'); assert.equal(tempColor(0).fg, '#1f2933')
  assert.equal(tempColor(null).bg, '#e5e7eb')
})

test('涨跌：以首个正有限 close 为基准；先判空后计算，不出现 −100% / Infinity / NaN', () => {
  const r = [{ close: null }, { close: 200 }, { close: null }, { close: 210 }, { close: 0 }, { close: 190 }]
  assert.deepEqual(priceChange(r).map((x) => (x === null ? null : Math.round(x * 1e9) / 1e9)), [null, 0, null, 5, null, -5])
  assert.deepEqual(priceChange([{ close: null }, { close: null }]), [null, null])
  assert.deepEqual(priceChange([]), [])
  for (const x of priceChange(r)) assert.ok(x === null || (Number.isFinite(x) && x !== -100))
})

test('不足 60 行显示实际起止日与条数；空序列"无数据"', () => {
  assert.equal(rangeLabel(rows(7)), '2026-08-01 至 2026-08-07，共 7 条')
  assert.equal(rangeLabel([]), '无数据')
})

test('视图：可用 / 各种不可用原因 / 不同版本 / 不兼容', () => {
  const ok = historyView(fixture(), { sha: 'a'.repeat(64), asOf: '2026-09-29' })
  assert.equal(ok.status, 'ok'); assert.equal(ok.units.SPY.pct[0], 0); assert.equal(ok.units.SPY.range, '2026-08-01 至 2026-09-29，共 60 条')
  for (const [r, t] of Object.entries(HISTORY_REASON_TEXT)) {
    assert.deepEqual(historyView({ schema: 'mw-sectors-history/1', available: false, reason: r, source_sha256: null }, { sha: 'a'.repeat(64), asOf: '2026-09-29' }), { status: 'unavailable', reason: t })
  }
  assert.equal(historyView(fixture(), { sha: 'c'.repeat(64), asOf: '2026-09-29' }).reason, '走势数据与行业表不是同一版本')
  assert.equal(historyView({ schema: 'x', available: true }, { sha: 'a'.repeat(64), asOf: '2026-09-29' }).reason, '走势数据与页面不兼容')
  const bad = fixture(); delete bad.units.XLB
  assert.equal(historyView(bad, { sha: 'a'.repeat(64), asOf: '2026-09-29' }).reason, '走势数据与页面不兼容')
  assert.deepEqual(historyView(null, { sha: 'a'.repeat(64), asOf: '2026-09-29' }, '读取失败'), { status: 'unavailable', reason: '读取失败' })
})

test('图表配置：温度为第 0 条阶梯线、visualMap 只作用于第 0 条、价格线灰色、null 断线', () => {
  const v = historyView(fixture(), { sha: 'a'.repeat(64), asOf: '2026-09-29' })
  for (const mode of ['temp', 'price', 'both']) for (const small of [true, false]) {
    const o = chartOption(v.units.SPY, mode, small)
    assert.deepEqual(o.series.map((s) => s.name), ['温度', '涨跌'])
    assert.equal(o.series[0].step, 'end'); assert.equal(o.series[0].yAxisIndex, 0); assert.equal(o.series[1].yAxisIndex, 1)
    assert.equal(o.visualMap.seriesIndex, 0); assert.equal(o.visualMap.min, -4); assert.equal(o.visualMap.max, 4)
    assert.deepEqual(o.visualMap.inRange.color, ['#185783', '#a9dfff', '#f2f3f5', '#ffc080', '#bd5900'])
    assert.equal(o.series[1].lineStyle.color, PRICE_GRAY); assert.equal(o.series[1].itemStyle.color, PRICE_GRAY)
    assert.equal(o.series[0].connectNulls, false); assert.equal(o.series[1].connectNulls, false)
    assert.deepEqual(o.legend.selected, { 温度: mode !== 'price', 涨跌: mode !== 'temp' })
  }
})

test('真实 ECharts：三种模式切换后系列数与顺序不变、价格线仍为灰色、visualMap 仍只指向第 0 条', () => {
  const f = fixture(); f.units.SPY[0].close = null; f.units.SPY[30].close = null; f.units.SPY[10].temp = null
  const u = historyView(f, { sha: 'a'.repeat(64), asOf: '2026-09-29' }).units.SPY
  assert.equal(u.pct[0], null); assert.equal(u.pct[30], null); assert.equal(u.pct[1], 0)
  const c = echarts.init(null, null, { renderer: 'svg', ssr: true, width: 800, height: 400 })
  c.setOption(chartOption(u, 'both', false), { notMerge: true })
  for (const mode of ['temp', 'price', 'both']) {
    c.setOption({ legend: { selected: modeSelected(mode) } })
    const o = c.getOption()
    assert.equal(o.series.length, 2); assert.deepEqual(o.series.map((s) => s.name), ['温度', '涨跌'])
    assert.equal(o.series[1].lineStyle.color, PRICE_GRAY)
    assert.deepEqual(o.visualMap.map((m) => m.seriesIndex), [0])
    const svg = c.renderToSVGString()
    assert.match(svg, /<svg/); assert.ok(!/NaN|Infinity/.test(svg), mode)
    if (mode !== 'temp') assert.match(svg, new RegExp(`stroke="${PRICE_GRAY}"`, 'i'))
  }
  c.dispose()
})

test('排序与 Element Plus 表格一致：按值比较、相等按原序、降序整体反转、取消排序恢复原序', () => {
  const us = [{ unit: 'A', t: 1 }, { unit: 'B', t: 3 }, { unit: 'C', t: 1 }, { unit: 'D', t: 2 }]
  assert.deepEqual(sortedUnits(us, 't', 'descending').map((x) => x.unit), ['B', 'D', 'C', 'A'])
  assert.deepEqual(sortedUnits(us, 't', 'ascending').map((x) => x.unit), ['A', 'C', 'D', 'B'])
  assert.deepEqual(sortedUnits(us, 't', null).map((x) => x.unit), ['A', 'B', 'C', 'D'])
})

function fakeInit() {
  const live = new Set(), log = []
  const init = (el) => {
    const c = { el, opts: [], setOption(o) { this.opts.push(o) }, resize() {}, dispose() { live.delete(c); log.push(['dispose', el]) } }
    live.add(c); log.push(['init', el]); return c
  }
  return { init, live, log }
}

test('控制器：正常 → 不可用 → 恢复，不可用时无存活实例、展开图关闭', () => {
  const f = fakeInit(), ctl = new TrendController(f.init)
  ctl.setPayload(fixture(), { sha: 'a'.repeat(64), asOf: '2026-09-29' })
  for (const u of UNITS) ctl.attach(`mini:${u}`, { u }, u)
  assert.equal(f.live.size, 13)
  assert.ok(ctl.open('SPY')); ctl.attach('big', { big: 1 }, 'SPY', false); assert.equal(f.live.size, 14)
  ctl.setMode('temp')
  const big = [...f.live].find((c) => c.el.big)
  assert.deepEqual(big.opts.at(-1), { legend: { selected: { 温度: true, 涨跌: false } } })
  ctl.setPayload({ schema: 'mw-sectors-history/1', available: false, reason: 'as_of_mismatch', source_sha256: null }, { sha: 'a'.repeat(64), asOf: '2026-09-29' })
  assert.equal(f.live.size, 0); assert.equal(ctl.expanded, null); assert.equal(ctl.view.status, 'unavailable')
  assert.equal(ctl.attach('mini:SPY', {}, 'SPY'), null); assert.equal(ctl.open('SPY'), false)
  ctl.setPayload(fixture(), { sha: 'a'.repeat(64), asOf: '2026-09-29' }); ctl.attach('mini:SPY', {}, 'SPY'); assert.equal(f.live.size, 1)
  ctl.disposeAll(); assert.equal(f.live.size, 0)
})

test('loadHistory：只请求一次给定 URL，HTTP / JSON 失败给原因', async () => {
  const calls = []
  const got = await loadHistory('/x.json', async (...a) => { calls.push(a); return { ok: true, json: async () => fixture() } })
  assert.equal(got.err, ''); assert.deepEqual(calls, [['/x.json', { cache: 'no-store' }]])
  assert.match((await loadHistory('/x', async () => ({ ok: false, status: 404 }))).err, /HTTP 404/)
  assert.match((await loadHistory('/x', async () => ({ ok: true, json: async () => { throw Error('bad') } }))).err, /bad/)
})

test('固定文字：趋势弱 / 趋势强，不写危险 / 安全', () => {
  assert.equal(LEGEND_TEXT, '趋势弱 ↔ 趋势强')
  assert.equal(FIXED_NOTE, '颜色表示该单元自身历史中的趋势位置，不是风险预测或买卖信号；温度高低与未来涨跌的关系未经检验。')
})

// ================================================================ R1 修补
test('I01：SHA 相同但 as_of 不同 → 不可用（截至日不一致）；两者都一致才可用', () => {
  const f = fixture()
  assert.equal(historyView(f, { sha: 'a'.repeat(64), asOf: '2026-09-28' }).reason, '走势数据与行业表的截至日不一致')
  assert.equal(historyView(f, { sha: 'a'.repeat(64), asOf: '2026-09-29' }).status, 'ok')
  assert.equal(historyView(f, { sha: '', asOf: '' }).status, 'unavailable')
})

for (const [name, edit] of Object.entries(BAD_ROWS)) {
  test(`I02：非法结构（${name}）→ "不兼容"的不可用视图，不抛异常`, () => {
    const f = fixture(); edit(f)
    const asOf = name === 'as_of 非法' ? '2026-9-29' : '2026-09-29'
    assert.deepEqual(historyView(f, { sha: 'a'.repeat(64), asOf }), { status: 'unavailable', reason: '走势数据与页面不兼容' })
  })
}

test('I02：与生成器同一规则的合法边界（null、−4、+4、闰日、空序列）', () => {
  const f = fixture()
  f.units.SPY[0].close = null; f.units.SPY[1].temp = null; f.units.SPY[2].temp = -4; f.units.SPY[3].temp = 4; f.units.XLB = []
  assert.equal(historyView(f, { sha: 'a'.repeat(64), asOf: '2026-09-29' }).status, 'ok')
  assert.equal(rowOk({ date: '2028-02-29', close: 1, temp: 0 }, '2028-03-01'), true)
  assert.equal(rowOk({ date: '2027-02-29', close: 1, temp: 0 }, '2028-03-01'), false)
})
