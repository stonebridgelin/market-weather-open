// T07：期望为签发设计中的字面值/既有冻结向量，不由显示函数生成。
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import * as A from '../src/stock_analysis.js'
import * as S from '../src/stocks.js'

const row = (ticker, extra = {}) => ({ ticker, name: '同名中文', status: 'ok', date: '2026-10-30', gics_sector: '金融', sector_etf: 'XLF', ...extra })
const input = (...stocks) => ({ available: true, stocks, d_ref: '2026-11-02' })
const invalid = [null, undefined, NaN, Infinity, -Infinity, '2', '', true, false, {}, [], () => 2]
function freeze(x) { if (x && typeof x === 'object') { Object.values(x).forEach(freeze); Object.freeze(x) } return x }

for (const [i, x] of invalid.entries()) test(`非法类型守卫 ${i}`, () => {
  assert.equal(A.ratioText(x), '缺失')
  assert.equal(A.historicalBeta(x), '缺失')
  assert.equal(A.changeText(x), '缺失')
  assert.deepEqual(A.temperatureCell(x), { text: '缺失', shade: null })
  assert.deepEqual(A.boundSectorCell(row('A', { sector_temp: x, sector_temp_date: '2026-10-30' })), { text: '缺失', mark: '', shade: null })
})
test('零、布尔、温度区间与变化整数', () => {
  assert.equal(A.ratioText(0, true), '0.0%')
  assert.equal(A.ratioText(Number.MAX_VALUE), '缺失')
  assert.equal(A.historicalBeta(-1.25), '-1.250')
  assert.equal(A.historicalBeta(0), '0.000')
  for (const [x, y] of [[true, '是'], [false, '否'], [0, '缺失'], ['true', '缺失']]) assert.equal(A.booleanText(x), y)
  for (const [x, y] of [[2, '+2'], [0, '0'], [-0, '0'], [-1, '-1'], [1.5, '缺失']]) assert.equal(A.changeText(x), y)
  for (const x of [-5, 5, 0.5, Number.MAX_VALUE]) assert.equal(A.temperatureCell(x).shade, null)
  assert.deepEqual(A.temperatureCell(0), { text: '0', shade: { background: '#f2f3f5', color: '#1f2933' } })
  assert.equal(A.temperatureCell(-4).text, '-4')
  assert.equal(A.temperatureCell(4).text, '4')
})
test('已审pct1共用向量，双符号模式', () => {
  const v = JSON.parse(readFileSync(new URL('../../web_build/tests/fixtures/pct1_vectors.json', import.meta.url)))
  for (const c of [...v.fixed, ...v.random]) {
    assert.equal(A.ratioText(c.x), c.s)
    const signed = c.s !== '缺失' && !c.s.startsWith('-') && c.s !== '0.0%' ? '+' + c.s : c.s
    assert.equal(A.ratioText(c.x, true), signed)
  }
})
test('映射唯一文案；非法名称/映射和null区别', () => {
  assert.equal(A.mappingText(row('A')), '金融（XLF）')
  assert.equal(A.mappingText(row('A', { sector_etf: null })), '金融（本设计无行业 ETF 映射）')
  for (const sector_etf of ['', '  ', undefined, 0, false, {}, []]) assert.equal(A.mappingText(row('A', { sector_etf })), '金融（映射信息缺失）')
  assert.equal(A.mappingText(row('A', { gics_sector: false })), '缺失（XLF）')
})
test('绑定行业温度日期守卫；不补值', () => {
  assert.deepEqual(A.boundSectorCell(row('A', { sector_temp: 0, sector_temp_date: '2026-10-30' })), { text: '0（2026-10-30）', mark: '', shade: { background: '#f2f3f5', color: '#1f2933' } })
  assert.equal(A.boundSectorCell(row('A', { sector_temp: -2, sector_temp_date: '2026-10-29' })).mark, '与个股记录日不同')
  for (const sector_temp_date of [null, undefined, '', ' ', 0, false, {}]) assert.deepEqual(A.boundSectorCell(row('A', { sector_temp: 2, sector_temp_date })), { text: '缺失', mark: '', shade: null })
})
test('选择身份、上限、顺序、重复、删除、清空、非法代码与不可用', () => {
  const s = freeze(input(row('C'), row('A'), row('BRK.B'), row('D')))
  let codes = []
  for (const c of ['C', 'BRK.B', 'A']) codes = A.addComparison(s, '', codes, c).codes
  assert.deepEqual(codes, ['C', 'BRK.B', 'A'])
  assert.deepEqual(A.addComparison(s, '', codes, 'A'), { codes, message: '' })
  assert.deepEqual(A.addComparison(s, '', codes, 'D'), { codes, message: '最多对照3个对象' })
  assert.deepEqual(A.removeComparison(codes, 'BRK.B'), ['C', 'A'])
  assert.deepEqual(A.reconcile(input(), '', codes, 'A'), { codes: [], detail: '' })
  for (const bad of ['<img>', '', undefined, 1, ' A', 'a']) assert.equal(A.currentStock(s, '', bad), null)
  assert.equal(A.currentStock(s, '', 'BRK.B').ticker, 'BRK.B')
  assert.equal(A.currentStock(input(row('A'), row('A')), '', 'A'), null)
  for (const x of [null, { available: false }, { available: true, stocks: null }]) assert.deepEqual(A.reconcile(x, '', codes, 'A'), { codes: [], detail: '' })
  assert.deepEqual(A.reconcile(s, '读取失败', codes, 'A'), { codes: [], detail: '' })
})
for (const status of ['stale', 'delisted']) test(`刷新 ${status} 清除`, () => {
  assert.deepEqual(A.reconcile(input(row('A', { status }), row('B')), '', ['A', 'B'], 'A'), { codes: ['B'], detail: '' })
})
test('刷新重新定位新对象，筛选不影响选择；原有字母序/停更契约', () => {
  const s = freeze(input(row('BRK.B'), row('A'), row('C', { status: 'stale' }), row('D', { status: 'delisted', status_date: '2026-10-01' })))
  assert.deepEqual(S.okRows(s).map(x => x.ticker), ['A', 'BRK.B'])
  assert.deepEqual(S.filterRows(S.okRows(s), '', 'brk.').map(x => x.ticker), ['BRK.B'])
  assert.deepEqual(S.filterRows(S.okRows(s), '信息技术', ''), [])
  assert.deepEqual(A.reconcile(s, '', ['A', 'BRK.B'], 'A'), { codes: ['A', 'BRK.B'], detail: 'A' })
  const newer = input(row('A', { name: '刷新值', beta_spy: 0 }))
  assert.equal(A.currentStock(newer, '', 'A').name, '刷新值')
  assert.deepEqual(S.inactiveRows(s).map(x => [x.status, x.since]), [['停更', null], ['退市', '2026-10-01']])
  assert.equal(S.sectorTempCell(row('A', { sector_temp: 1, sector_temp_date: '2026-10-29' })).mark, '与个股记录日不同')
})
test('详情字段、历史参照、无close，无差值；日期逐列', () => {
  const r = freeze(row('BRK.B', { temp_score: 0, temp_window_n: 756, temp_change_5d: 2, above_ma50: false, above_ma200: true, pct_vs_ma50: .0125, pct_vs_ma200: -.02, ret_22d: .03, drawdown_252d: -.1, beta_spy: -1, beta_sector: null, sector_temp: null, sector_temp_date: null, close: 999 }))
  const v = A.stockView(r, '2026-11-02')
  assert.deepEqual(v.metrics.map(x => x.text), ['0', '+2', '否', '是', '+1.2%', '-2.0%', '+3.0%', '-10.0%', '-1.000', '缺失', '缺失'])
  assert.equal(v.referenceDate, '2026-11-02')
  assert.ok(v.metrics.find(x => x.key === 'beta_spy').help.includes('252'))
  assert.ok(v.metrics.find(x => x.key === 'ret_22d').help.includes('未核实共同起点'))
  assert.ok(!JSON.stringify(v).includes('999'))
  assert.equal(A.datesMixed([r, row('A')]), false)
  assert.equal(A.datesMixed([r, row('A', { date: '2026-10-29' })]), true)
  assert.deepEqual(A.stockView(row('A', { sector_etf: 'XLK', gics_sector: '信息技术' }), '').mapping, '信息技术（XLK）')
})
test('原101池说明计数和日期不重算；新字段完整拒绝错误类型', () => {
  assert.equal(S.headline({ as_of: '2026-10-30', summary: { n_total: 101, n_ok: 99, n_above_ma200: 70, n_above_ma50: 61, dates_mixed: true } }), '截至 2026-10-30，池内 99 只中 70 只站上 200 日线、61 只站上 50 日线（共 101 只，2 只停更或退市未计）；各股记录日不齐（按各行列示）')
  for (const x of invalid) {
    const r = row('A', Object.fromEntries(['temp_score', 'temp_change_5d', 'above_ma50', 'above_ma200', 'pct_vs_ma50', 'pct_vs_ma200', 'ret_22d', 'drawdown_252d', 'beta_spy', 'beta_sector', 'sector_temp'].map(k => [k, x])))
    const v = A.stockView(freeze(r), null)
    for (const m of v.metrics) {
      if (['above_ma50', 'above_ma200'].includes(m.key) && typeof x === 'boolean') assert.equal(m.text, x ? '是' : '否')
      else assert.equal(m.text, '缺失')
    }
  }
})

// 网页小修卡 A（个股温度彩色配色）：独立字面锚点，不靠两个函数互相比较。
import * as SA from '../src/sector_analysis.js'
import * as H from '../src/components/sectorsHistory.js'
test('小修A：九档背景与行业页逐档相同，字面锚点', () => {
  for (let t = -4; t <= 4; t++) {
    const own = A.temperatureCell(t), sector = SA.temperatureCell(t)
    assert.equal(own.text, String(t))
    assert.equal(own.shade.background, sector.style.background, `档 ${t}`)
  }
  assert.equal(A.temperatureCell(-4).shade.background, '#185783')
  assert.equal(A.temperatureCell(0).shade.background, '#f2f3f5')
  assert.equal(A.temperatureCell(4).shade.background, '#bd5900')
  assert.equal(A.temperatureCell(-0).shade.background, '#f2f3f5')
  for (const x of [undefined, null, -5, 5, 0.5, -0.5, NaN]) assert.deepEqual(A.temperatureCell(x), { text: '缺失', shade: null })
})
test('小修A：行业温度列有日期且温度合法才着色，标记在色块外', () => {
  const same = A.boundSectorCell(row('A', { sector_temp: -4, sector_temp_date: '2026-10-30' }))
  assert.deepEqual(same, { text: '-4（2026-10-30）', mark: '', shade: { background: '#185783', color: '#ffffff' } })
  const diff = A.boundSectorCell(row('A', { sector_temp: 4, sector_temp_date: '2026-10-29' }))
  assert.equal(diff.text, '4（2026-10-29）'); assert.equal(diff.mark, '与个股记录日不同'); assert.equal(diff.shade.background, '#bd5900')
  for (const p of [{ sector_temp: 5, sector_temp_date: '2026-10-30' }, { sector_temp: 0.5, sector_temp_date: '2026-10-30' }, { sector_temp: null, sector_temp_date: '2026-10-30' }, { sector_temp: 2, sector_temp_date: null }])
    assert.deepEqual(A.boundSectorCell(row('A', p)), { text: '缺失', mark: '', shade: null })
})
test('小修A：个股固定句与行业页固定句只差主语一处', () => {
  assert.equal(A.STOCK_FIXED_NOTE, '颜色表示该股票自身历史中的趋势位置，不是风险预测或买卖信号；温度高低与未来涨跌的关系未经检验。')
  assert.equal(H.FIXED_NOTE, '颜色表示该单元自身历史中的趋势位置，不是风险预测或买卖信号；温度高低与未来涨跌的关系未经检验。')
  const a = [...A.STOCK_FIXED_NOTE], b = [...H.FIXED_NOTE]
  assert.equal(a.length, b.length)
  const diffAt = a.map((c, i) => c === b[i] ? -1 : i).filter(i => i >= 0)
  assert.deepEqual(diffAt, [5, 6])
  assert.equal(diffAt.map(i => a[i]).join(''), '股票'); assert.equal(diffAt.map(i => b[i]).join(''), '单元')
  assert.equal(A.LEGEND_TEXT, '趋势弱 ↔ 趋势强')
  assert.ok(A.SECTOR_TEMP_REF_NOTE.includes('以对应行业 ETF 自身历史为参照'))
  assert.ok(A.SECTOR_TEMP_REF_NOTE.includes('颜色只表示该 ETF 自身历史中的趋势位置'))
})
test('重写后的个股页及共用对照表不引入排名或有效期判断', () => {
  for (const file of ['pages/Stocks.vue', 'components/MarketTable.vue']) {
    const source = readFileSync(new URL('../src/' + file, import.meta.url), 'utf8')
    for (const word of ['序号', '排名', '名次', '过期']) assert.ok(!source.includes(word), word)
  }
})
test('附注C：validStockWindows 只校验 temp_window_n（三处同一规则的前端一处）', () => {
  const ok = (extra = {}) => ({ ticker: 'A', status: 'ok', temp_score: 0, temp_window_n: 756, ...extra })
  const inactive = (status, n = null) => ({ ticker: 'Z', status, temp_score: null, temp_window_n: n })
  for (const [n, t] of [[0, null], [251, null], [252, null], [755, null], [252, 0], [755, 0], [756, 0]])
    assert.equal(S.validStockWindows([ok({ temp_window_n: n, temp_score: t }), inactive('stale'), inactive('delisted')]), true, `${n}/${t}`)
  const missing = ok(); delete missing.temp_window_n
  for (const row of [missing, ok({ temp_window_n: true }), ok({ temp_window_n: false }), ok({ temp_window_n: '252' }), ok({ temp_window_n: 252.5 }),
    ok({ temp_window_n: null }), ok({ temp_window_n: -1 }), ok({ temp_window_n: 757 }), ok({ temp_window_n: 756, temp_score: null }),
    ok({ temp_window_n: 251 }), inactive('stale', 0), inactive('delisted', 756), null])
    assert.equal(S.validStockWindows([ok(), row]), false, JSON.stringify(row))
  assert.equal(S.validStockWindows(undefined), false)
  assert.equal(S.STOCKS_SCHEMA, 'mw-stocks/2')
})
