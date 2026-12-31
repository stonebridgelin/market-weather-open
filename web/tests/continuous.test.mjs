import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { sourceState, combineSources, validateForward, boundaries, zoomRange, validDate } from '../src/continuous.js'
import { fixture } from './replay_fixture.mjs'
const archive = fixture()
const fulfilled = value => ({ status: 'fulfilled', value })
const rejected = { status: 'rejected', reason: Error('网络失败') }
const replay = () => sourceState(fulfilled(structuredClone(archive)), 'replay')
const forward = (dates = ['2026-11-02', '2026-11-03']) => sourceState(fulfilled({ rows: dates.map(date => ({ date, spx_close: null })) }), 'forward')
const failed = () => sourceState(rejected, 'forward')

test('五条判定顺序：边界优先于单段失败，双合法顺序异常，双失败，单失败，合法拼接', () => {
  const r = replay(), f = forward()
  assert.equal(combineSources(r, forward(['2026-10-30'])).error, '数据边界异常')
  assert.equal(combineSources(failed(), forward(['2026-10-30'])).error, '数据边界异常')
  // 防御第二条：已合法终态的拼接顺序异常不得显示（实际来源契约比这里更严格）。
  const reversed = { ok: true, rows: [{date:'2026-11-03'}, {date:'2026-11-02'}] }
  assert.equal(combineSources(r, reversed).error, '数据边界异常')
  assert.equal(combineSources({ok:true, rows:[{date:'2026-11-02'}]}, f).error, '数据边界异常')
  assert.equal(combineSources(failed(), failed()).error, '两段暂不可用')
  assert.equal(combineSources(r, failed()).rows.length, 711)
  assert.equal(combineSources(failed(), f).rows.length, 2)
  const both = combineSources(r, f)
  assert.equal(both.error, ''); assert.equal(both.rows.length, 713)
  assert.equal(both.rows[710].source, 'replay'); assert.equal(both.rows[711].source, 'forward')
  assert.equal(r.rows[0].source, undefined); assert.equal(f.rows[0].source, undefined)
})
for (const dates of [['2026-11-02','2026-11-02','2026-11-03'], ['2026-11-03','2026-11-02','2026-11-04'], ['2026-11-02','2026-02-30','2026-11-04'], ['2026-11-2'], ['0000-01-01']]) test('四文件通过后仍拒绝前瞻日期序列 '+dates.join(','), () => {
  const f = forward(dates)
  assert.equal(f.ok, false); assert.equal(f.reason, '校验')
  assert.equal(combineSources(replay(),f).rows.length,711)
})
test('真实公历、闰日与规范格式', () => {
  for (const s of ['2024-02-29','2000-02-29','0001-01-01']) assert.equal(validDate(s),true)
  for (const s of ['1900-02-29','2026-13-01','2026-00-01','2026-01-00',null]) assert.equal(validDate(s),false)
  assert.throws(()=>validateForward({rows:null})); assert.throws(()=>validateForward({rows:[null]}))
})
test('回算空/越界先被契约拒绝；非法输入不进入边界检查；真实四文件重试只采用最终批次', async t => {
  for (const edit of [x=>{x.rows=[]},x=>{x.rows[710].date='2026-11-02'}]) {
    const a=structuredClone(archive); edit(a)
    const r=sourceState(fulfilled(a),'replay'); assert.equal(r.ok,false)
    const v=combineSources(r,forward()); assert.equal(v.error,''); assert.equal(v.rows.length,2)
  }
  const refused={status:'rejected',reason:Error('四文件不一致'),value:{rows:[{date:'2026-10-30'}]}}
  assert.equal(combineSources(replay(),sourceState(refused,'forward')).error,'')
  // 执行原 loadAll/checkConsistent；首批版本不一致，末批合法。
  // 两方向都测：末批越界不能被首批安全日期掩盖，末批安全也不能混入首批越界行。
  const code = readFileSync(new URL('../src/data.js', import.meta.url),'utf8').replace('import.meta.env.BASE_URL', "'/'")
  const { loadAll, REQUIRED_FIELDS, CONTRACT } = await import('data:text/javascript;base64,' + Buffer.from(code).toString('base64'))
  const originalFetch = globalThis.fetch
  t.after(() => { globalThis.fetch = originalFetch })
  for (const finalDate of ['2026-11-02','2026-10-30']) {
    let calls = 0
    globalThis.fetch = async url => {
      const batch = calls++ < 4 ? 0 : 1
      const date = batch ? finalDate : finalDate === '2026-11-02' ? '2026-10-30' : '2026-11-02'
      const row = { ...Object.fromEntries(Object.keys(REQUIRED_FIELDS).map(k => [k,null])), date, payload_hash:'a'.repeat(64) }
      const common = { contract:CONTRACT, version:'batch-' + batch }
      const files = { latest:{...common, version:batch ? common.version : 'mismatch', row}, history:{...common,rows:[row]},
        build:{...common,latest_record_date:date,last_payload_hash:row.payload_hash},
        schema:{...common,fields:Object.fromEntries(Object.entries(REQUIRED_FIELDS).map(([k,type])=>[k,{type}]))} }
      return {ok:true,json:async()=>files[url.split('/').at(-1).split('.')[0]]}
    }
    const selected = await loadAll(2,async()=>{})
    assert.equal(calls,8); assert.equal(selected.rows[0].date,finalDate)
    const view = combineSources(replay(),sourceState(fulfilled(selected),'forward'))
    assert.equal(view.error,finalDate==='2026-10-30' ? '数据边界异常' : '')
    assert.equal(view.rows.length,finalDate==='2026-10-30' ? 0 : 712)
  }
})
test('空前瞻合法、空数组/单条、边界索引和三个锚点', () => {
  const r=replay(), empty=forward([])
  assert.equal(empty.ok,true); assert.equal(combineSources(r,empty).error,'')
  const both=combineSources(r,forward()).rows, a=combineSources(r,failed()).rows, b=combineSources(failed(),forward()).rows
  assert.equal(boundaries(both).anchor,710); assert.equal(boundaries(a).anchorDate,'2026-10-30')
  assert.equal(boundaries(b).anchor,0); assert.equal(boundaries(b).anchorDate,'2026-11-02')
  assert.deepEqual(boundaries(both).segments.map(s=>[s.source,s.start,s.end]),[['replay',0,710],['forward',711,712]])
  assert.deepEqual(boundaries([]).segments,[]); assert.equal(boundaries([]).anchor,null)
  assert.deepEqual(zoomRange([]),[0,0]); assert.deepEqual(zoomRange(b.slice(0,1)),[0,0]); assert.deepEqual(zoomRange(b,'replay'),[0,1])
})
test('缩放只按已加载索引，126条、不足126条、分界前后30条及回算入口', () => {
  const rows=combineSources(replay(),forward()).rows
  assert.deepEqual(zoomRange(rows),[587,712]); assert.deepEqual(zoomRange(rows,'replay'),[0,710])
  assert.deepEqual(zoomRange(rows,'boundary'),[680,712]); assert.deepEqual(zoomRange(rows.slice(0,100)),[0,99]); assert.deepEqual(zoomRange(Array.from({length:200},(_,i)=>({source:'forward',date:String(i)})),'replay'),[0,199])
  const text=readFileSync(new URL('../src/continuous.js',import.meta.url),'utf8')
  assert.doesNotMatch(text,/\bDate\s*\(|\bDate\.now|new Date/)
})

test('历史显示继续禁止计算表现指标、预测或价格变换', () => {
  const files = ['continuous.js', 'pages/History.vue', 'App.vue']
  const forbidden = /命中率|准确率|收益率|最大回撤|hitRate|accuracyRate|totalReturn|maxDrawdown|winRate|\.spx_close\s*[-/+*]|spx_close\s*\)\s*[-/+*]/
  for (const file of files) assert.doesNotMatch(readFileSync(new URL('../src/' + file, import.meta.url), 'utf8'), forbidden, file)
  for (const bad of ['const hitRate = wins / total', 'r.spx_close / previous.spx_close', '<p>命中率</p>']) assert.match(bad, forbidden)
})
